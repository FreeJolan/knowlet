#!/usr/bin/env bash
# Sign every Mach-O file in the onedir backend sidecars for notarization.
#
# usage: sign-sidecars.sh <knowlet-sidecars dir> <signing identity> <entitlements.plist>
#
# Each sidecar folder (knowlet-backend-<arch>/) holds the PyInstaller
# bootloader `knowlet-backend` plus `_internal/` with the Python runtime,
# extension modules and bundled dylibs. All of them need the hardened
# runtime and a timestamp. Libraries are signed first and each executable
# last, so its signature covers already-signed code. The executable gets
# the entitlements (disable-library-validation: it loads the bundled
# Python, which carries our signature, not Apple's).
set -euo pipefail

SIDECARS="$1"
IDENTITY="$2"
ENTITLEMENTS="$3"

is_macho() {
  file -b "$1" | grep -q "Mach-O"
}

for dir in "$SIDECARS"/knowlet-backend-*; do
  [[ -d "$dir" ]] || continue
  exe="$dir/knowlet-backend"
  if [[ ! -f "$exe" ]]; then
    echo "missing sidecar executable: $exe" >&2
    exit 1
  fi
  count=0
  while IFS= read -r -d '' f; do
    [[ "$f" == "$exe" ]] && continue
    if is_macho "$f"; then
      codesign --force --options runtime --timestamp --sign "$IDENTITY" "$f"
      count=$((count + 1))
    fi
  done < <(find "$dir" -type f -print0)
  codesign --force --options runtime --timestamp --entitlements "$ENTITLEMENTS" \
    --sign "$IDENTITY" "$exe"
  echo "signed $exe and $count bundled Mach-O file(s)"
done
