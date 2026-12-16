#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
TAURI="$ROOT/frontend/src-tauri"
BIN_DIR="$TAURI/binaries"
# PyInstaller onedir output per architecture (a folder, shipped as an app
# resource). onedir instead of onefile: a onefile binary unpacks itself into
# a temp dir on every run, which cost 4-6 s per `knowlet` call and per app
# launch; onedir starts in ~0.3 s (ADR-0030 §5).
SIDECAR_DIR="$BIN_DIR/sidecars"
# Local / VM test builds can skip the Intel sidecar: KNOWLET_SIDECAR_ARCHES=aarch64.
SIDECAR_ARCHES="${KNOWLET_SIDECAR_ARCHES:-aarch64 x86_64}"
BUILD_ROOT="${KNOWLET_SIDECAR_BUILD_ROOT:-$TAURI/target/sidecars}"
PYINSTALLER_VERSION="6.20.0"
CRYPTOGRAPHY_VERSION="48.0.0"

export LANG="en_US.UTF-8"
export LC_ALL="en_US.UTF-8"
export LC_CTYPE="en_US.UTF-8"

mkdir -p "$BIN_DIR" "$SIDECAR_DIR" "$BUILD_ROOT"
# tauri-build copies resources into target/<profile>/knowlet-sidecars/. A
# target dir from before the onedir switch holds each sidecar there as a
# file, which blocks creating the folder ("Not a directory").
rm -rf "$TAURI"/target/*/knowlet-sidecars "$TAURI"/target/*/*/knowlet-sidecars

# Runtime dependencies come from uv.lock, the same versions CI tests against,
# never from a fresh PyPI resolution of pyproject's '>=' lower bounds. The lock
# is universal, so one export serves both architectures (markers are evaluated
# against each venv's interpreter at install time).
LOCKED_REQUIREMENTS="$BUILD_ROOT/requirements-locked.txt"
uv export \
  --project "$ROOT" \
  --frozen \
  --no-dev \
  --no-emit-project \
  --extra sync \
  --format requirements-txt \
  --output-file "$LOCKED_REQUIREMENTS"

# Keep the Intel build on a cryptography release that ships a macOS universal2
# wheel. Newer source-only resolutions require a cross-compiled OpenSSL
# toolchain when this script runs on an Apple Silicon release runner, so a lock
# bump of cryptography must be checked against that before changing this pin.
if ! grep -q "^cryptography==$CRYPTOGRAPHY_VERSION[ ;\\]" "$LOCKED_REQUIREMENTS"; then
  echo "uv.lock pins a cryptography version other than $CRYPTOGRAPHY_VERSION;" >&2
  echo "verify it ships a macOS universal2 wheel, then update CRYPTOGRAPHY_VERSION." >&2
  exit 1
fi

build_one() {
  local label="$1"
  local target_triple="$2"
  local python_request="$3"
  shift 3
  local arch_prefix=("$@")

  local venv="$BUILD_ROOT/venv-$label"
  local dist="$BUILD_ROOT/dist-$label"
  local work="$BUILD_ROOT/build-$label"
  local spec="$BUILD_ROOT/spec-$label"
  local output="$SIDECAR_DIR/knowlet-backend-$target_triple"

  rm -rf "$venv" "$dist" "$work" "$spec"
  uv venv "$venv" --python "$python_request"
  uv pip install --python "$venv/bin/python" --requirements "$LOCKED_REQUIREMENTS"
  # PyInstaller is build tooling, not a locked runtime dependency; constrain it
  # by the lock so it cannot move any shared package off the locked version.
  uv pip install \
    --python "$venv/bin/python" \
    --constraints "$LOCKED_REQUIREMENTS" \
    "pyinstaller==$PYINSTALLER_VERSION"
  # --no-deps keeps uv.lock the single source of dependency versions.
  uv pip install --python "$venv/bin/python" --no-deps "$ROOT"
  local python_cmd=("$venv/bin/python")
  if ((${#arch_prefix[@]})); then
    python_cmd=("${arch_prefix[@]}" "$venv/bin/python")
  fi

  (
    cd "$ROOT"
    "${python_cmd[@]}" -m PyInstaller \
      --clean \
      --onedir \
      --noconfirm \
      --name knowlet-backend \
      --collect-binaries sqlite_vec \
      --collect-data knowlet.core.agent_skill \
      --exclude-module sentence_transformers \
      --exclude-module torch \
      --exclude-module transformers \
      --exclude-module scipy \
      --exclude-module sklearn \
      --distpath "$dist" \
      --workpath "$work" \
      --specpath "$spec" \
      knowlet/__main__.py
  )

  rm -rf "$output"
  # ditto keeps symlinks and extended attributes as PyInstaller wrote them.
  ditto "$dist/knowlet-backend" "$output"
  chmod 755 "$output/knowlet-backend"
  file "$output/knowlet-backend"
}

placeholder_sidecar() {
  local target_triple="$1"
  local output="$SIDECAR_DIR/knowlet-backend-$target_triple"
  echo "warning: skipping the $target_triple sidecar (KNOWLET_SIDECAR_ARCHES); test builds only" >&2
  rm -rf "$output"
  mkdir -p "$output"
}

if [[ " $SIDECAR_ARCHES " == *" aarch64 "* ]]; then
  build_one "aarch64" "aarch64-apple-darwin" "cpython-3.12.13-macos-aarch64-none"
else
  placeholder_sidecar "aarch64-apple-darwin"
fi
if [[ " $SIDECAR_ARCHES " == *" x86_64 "* ]]; then
  build_one "x86_64" "x86_64-apple-darwin" "cpython-3.12.13-macos-x86_64-none" arch -x86_64
else
  placeholder_sidecar "x86_64-apple-darwin"
fi

UNIVERSAL_OUTPUT="$BIN_DIR/knowlet-backend-universal-apple-darwin"
LAUNCHER_SRC="$BUILD_ROOT/knowlet-backend-launcher.c"
cat >"$LAUNCHER_SRC" <<'C'
#include <libgen.h>
#include <mach-o/dyld.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static const char *backend_name(void) {
#if defined(__x86_64__)
  return "knowlet-backend-x86_64-apple-darwin";
#elif defined(__aarch64__) || defined(__arm64__)
  return "knowlet-backend-aarch64-apple-darwin";
#else
  return NULL;
#endif
}

static int exec_backend(const char *path, int argc, char **argv) {
  if (access(path, X_OK) != 0) {
    return -1;
  }

  char **child_argv = calloc((size_t)argc + 1, sizeof(char *));
  if (child_argv == NULL) {
    perror("calloc");
    return -1;
  }

  child_argv[0] = (char *)path;
  for (int i = 1; i < argc; i++) {
    child_argv[i] = argv[i];
  }
  execv(path, child_argv);
  perror(path);
  free(child_argv);
  return -1;
}

int main(int argc, char **argv) {
  const char *name = backend_name();
  if (name == NULL) {
    fprintf(stderr, "Knowlet backend does not support this CPU architecture.\n");
    return 127;
  }

  char raw_exe[PATH_MAX];
  uint32_t raw_size = sizeof(raw_exe);
  if (_NSGetExecutablePath(raw_exe, &raw_size) != 0) {
    fprintf(stderr, "Unable to resolve Knowlet backend launcher path.\n");
    return 127;
  }

  char resolved_exe[PATH_MAX];
  const char *exe_path = realpath(raw_exe, resolved_exe) != NULL ? resolved_exe : raw_exe;

  char dir_buffer[PATH_MAX];
  if (strlen(exe_path) >= sizeof(dir_buffer)) {
    fprintf(stderr, "Knowlet backend launcher path is too long.\n");
    return 127;
  }
  strcpy(dir_buffer, exe_path);
  char *exe_dir = dirname(dir_buffer);

  /* In the app bundle: Contents/Resources/knowlet-sidecars/<name>/.
     Next to the launcher in binaries/: sidecars/<name>/ (build checks). */
  char candidate[PATH_MAX];
  if (snprintf(candidate, sizeof(candidate), "%s/../Resources/knowlet-sidecars/%s/knowlet-backend", exe_dir, name) < (int)sizeof(candidate)) {
    exec_backend(candidate, argc, argv);
  }

  if (snprintf(candidate, sizeof(candidate), "%s/sidecars/%s/knowlet-backend", exe_dir, name) < (int)sizeof(candidate)) {
    exec_backend(candidate, argc, argv);
  }

  fprintf(stderr, "Knowlet backend sidecar not found for %s.\n", name);
  return 127;
}
C

clang \
  -arch arm64 \
  -arch x86_64 \
  -O2 \
  -mmacosx-version-min=13.0 \
  "$LAUNCHER_SRC" \
  -o "$UNIVERSAL_OUTPUT"
chmod 755 "$UNIVERSAL_OUTPUT"
file "$UNIVERSAL_OUTPUT"
# Single-architecture builds (`tauri build --target <arch>`, debug / VM test
# builds) look up the external binary under their own triple. The launcher
# is universal, so it serves those too.
for triple in aarch64-apple-darwin x86_64-apple-darwin; do
  cp "$UNIVERSAL_OUTPUT" "$BIN_DIR/knowlet-backend-$triple"
done
# --version proves the bundle starts; `agent skill` proves the Skill files
# (package data, read through importlib.resources) made it into the bundle,
# so Settings → Agents can't fail at install time.
if [[ " $SIDECAR_ARCHES " == *" aarch64 "* ]]; then
  "$UNIVERSAL_OUTPUT" --version
  "$UNIVERSAL_OUTPUT" agent skill >/dev/null
fi
if [[ " $SIDECAR_ARCHES " == *" x86_64 "* ]]; then
  arch -x86_64 "$UNIVERSAL_OUTPUT" --version
  arch -x86_64 "$UNIVERSAL_OUTPUT" agent skill >/dev/null
fi
