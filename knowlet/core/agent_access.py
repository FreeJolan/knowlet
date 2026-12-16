"""Give external agents access to knowlet (ADR-0030 §5).

Two things get installed on the user's machine:

- the **knowlet Agent Skill** (``knowlet/core/agent_skill/``), copied into the
  skills folder each agent reads;
- a **`knowlet` command**: a small shell script in ``~/.local/bin`` that
  runs the CLI bundled inside the desktop app.

Both are marked as knowlet-managed, so knowlet only ever replaces or
removes what it installed itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from importlib import resources
from pathlib import Path

from knowlet import __version__
from knowlet.core.vault import atomic_write_text

SKILL_NAME = "knowlet"
_SKILL_MARKER = ".knowlet-skill.json"
_SHIM_MARKER = "# knowlet-shim: managed by the Knowlet app"
SHIM_NAME = "knowlet"

# Env the desktop app sets on its backend sidecar: the path of the CLI
# inside the app bundle, which the `knowlet` command shim execs.
DESKTOP_CLI_PATH_ENV = "KNOWLET_DESKTOP_CLI_PATH"


class AgentAccessError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


# ------------------------------------------------------------------ skill


@dataclass(frozen=True)
class SkillTarget:
    id: str
    label: str
    skills_dir: Path
    detect: tuple[Path, ...]

    @property
    def path(self) -> Path:
        return self.skills_dir / SKILL_NAME

    def detected(self) -> bool:
        return not self.detect or any(p.exists() for p in self.detect)


def skill_targets(home: Path | None = None) -> list[SkillTarget]:
    """Where each agent reads user-level skills from.

    - Claude Code: ``~/.claude/skills``.
    - ``~/.agents/skills``: the cross-tool location read by Codex, Cursor,
      Gemini CLI and the Antigravity app / CLI. Always offered.
    - Antigravity: ``~/.gemini/config/skills``, the one location its app,
      CLI and IDE all read.
    """
    h = home or Path.home()
    return [
        SkillTarget("claude-code", "Claude Code", h / ".claude" / "skills", (h / ".claude",)),
        SkillTarget("agents", "Codex / Cursor / Gemini CLI", h / ".agents" / "skills", ()),
        SkillTarget(
            "antigravity",
            "Antigravity",
            h / ".gemini" / "config" / "skills",
            (h / ".gemini" / "antigravity", h / ".gemini" / "config"),
        ),
    ]


def _target(target_id: str, home: Path | None) -> SkillTarget:
    for t in skill_targets(home):
        if t.id == target_id:
            return t
    raise AgentAccessError("unknown_target", f"unknown agent target: {target_id}")


def bundled_skill_files() -> dict[str, bytes]:
    """The skill files shipped with this knowlet version, by file name."""
    root = resources.files("knowlet.core.agent_skill")
    return {
        entry.name: entry.read_bytes()
        for entry in root.iterdir()
        if entry.is_file() and entry.name.endswith(".md")
    }


@dataclass(frozen=True)
class SkillTargetStatus:
    id: str
    label: str
    path: str
    detected: bool
    installed: bool
    managed: bool
    up_to_date: bool
    installed_version: str | None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _skill_status(target: SkillTarget) -> SkillTargetStatus:
    path = target.path
    installed = path.exists() or path.is_symlink()
    marker = path / _SKILL_MARKER
    managed = installed and not path.is_symlink() and marker.is_file()
    version: str | None = None
    if managed:
        try:
            version = json.loads(marker.read_text(encoding="utf-8")).get("version")
        except (OSError, ValueError, AttributeError):
            version = None
    up_to_date = managed and all(
        (path / name).is_file() and (path / name).read_bytes() == data
        for name, data in bundled_skill_files().items()
    )
    return SkillTargetStatus(
        id=target.id,
        label=target.label,
        path=str(path),
        detected=target.detected(),
        installed=installed,
        managed=managed,
        up_to_date=up_to_date,
        installed_version=version,
    )


def skill_status(home: Path | None = None) -> list[SkillTargetStatus]:
    return [_skill_status(t) for t in skill_targets(home)]


def default_skill_targets(home: Path | None = None) -> list[str]:
    """Targets ``knowlet agent install`` uses when none are named: every
    agent found on this machine, plus the shared location."""
    return [t.id for t in skill_targets(home) if t.detected()]


def install_skill(target_id: str, *, home: Path | None = None) -> SkillTargetStatus:
    """Copy the bundled skill into ``target_id``'s skills folder.
    Refuses to touch a skill of the same name knowlet did not install."""
    target = _target(target_id, home)
    status = _skill_status(target)
    if status.installed and not status.managed:
        raise AgentAccessError(
            "skill_conflict",
            f"{target.path} already exists and was not installed by knowlet; move it away first",
        )
    files = bundled_skill_files()
    target.path.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        atomic_write_text(target.path / name, data.decode("utf-8"))
    for stale in target.path.iterdir():
        if stale.is_file() and stale.name not in files and stale.name != _SKILL_MARKER:
            stale.unlink()
    digest = hashlib.sha256(files.get("SKILL.md", b"")).hexdigest()
    atomic_write_text(
        target.path / _SKILL_MARKER,
        json.dumps({"managed_by": "knowlet", "version": __version__, "sha256": digest}) + "\n",
    )
    return _skill_status(target)


def uninstall_skill(target_id: str, *, home: Path | None = None) -> SkillTargetStatus:
    target = _target(target_id, home)
    status = _skill_status(target)
    if status.installed and not status.managed:
        raise AgentAccessError(
            "skill_conflict", f"{target.path} was not installed by knowlet; leaving it alone"
        )
    if status.installed:
        shutil.rmtree(target.path)
    return _skill_status(target)


# ------------------------------------------------------------------ command shim


def default_bin_dir(home: Path | None = None) -> Path:
    """``~/.local/bin``: user-writable (no admin prompt) and already on the
    PATH of anyone who installed Claude Code with its native installer."""
    return (home or Path.home()) / ".local" / "bin"


def desktop_cli_path() -> Path | None:
    raw = os.environ.get(DESKTOP_CLI_PATH_ENV, "").strip()
    return Path(raw) if raw else None


@dataclass(frozen=True)
class CliShimStatus:
    path: str
    bin_dir: str
    installed: bool
    managed: bool
    target: str | None
    points_to_current: bool
    on_path: bool | None
    shadowed_by: str | None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


_EXEC_LINE = re.compile(r"^exec (.+) \"\$@\"$", re.MULTILINE)


def _shim_target(text: str) -> str | None:
    m = _EXEC_LINE.search(text)
    if not m:
        return None
    try:
        parts = shlex.split(m.group(1))
    except ValueError:
        return None
    return parts[0] if len(parts) == 1 else None


def cli_shim_status(
    bin_dir: Path, *, executable: Path | None = None, check_path: bool = False
) -> CliShimStatus:
    shim = bin_dir / SHIM_NAME
    installed = shim.exists() or shim.is_symlink()
    text = ""
    if installed and shim.is_file() and not shim.is_symlink():
        try:
            text = shim.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            text = ""
    managed = _SHIM_MARKER in text
    target = _shim_target(text) if managed else None
    on_path: bool | None = None
    shadowed: str | None = None
    if check_path:
        dirs = login_shell_path()
        if dirs is not None:
            on_path = any(_same_dir(Path(d), bin_dir) for d in dirs)
            first = _first_on_path(SHIM_NAME, dirs)
            if first is not None and not _same_dir(first.parent, bin_dir):
                shadowed = str(first)
    return CliShimStatus(
        path=str(shim),
        bin_dir=str(bin_dir),
        installed=installed,
        managed=managed,
        target=target,
        points_to_current=bool(managed and executable is not None and target == str(executable)),
        on_path=on_path,
        shadowed_by=shadowed,
    )


def install_cli_shim(
    bin_dir: Path, *, executable: Path, recent_vaults: Path | None = None
) -> CliShimStatus:
    """Write ``<bin_dir>/knowlet``, a script that runs ``executable`` (the
    CLI inside the app bundle). ``recent_vaults`` is the desktop app's
    recent-vault list, so the command finds the vault the app has open.
    Replaces an earlier knowlet-managed script; never anything else."""
    shim = bin_dir / SHIM_NAME
    status = cli_shim_status(bin_dir)
    if status.installed and not status.managed:
        raise AgentAccessError(
            "cli_conflict",
            f"{shim} already exists and was not installed by knowlet; move it away first",
        )
    lines = ["#!/bin/sh", _SHIM_MARKER, "# Reinstall from Knowlet → Settings → Agents to update."]
    if recent_vaults is not None:
        lines += [
            'if [ -z "${KNOWLET_DESKTOP_RECENT_VAULTS:-}" ]; then',
            f"  KNOWLET_DESKTOP_RECENT_VAULTS={shlex.quote(str(recent_vaults))}",
            "  export KNOWLET_DESKTOP_RECENT_VAULTS",
            "fi",
        ]
    lines.append(f'exec {shlex.quote(str(executable))} "$@"')
    bin_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(shim, "\n".join(lines) + "\n")
    shim.chmod(0o755)
    return cli_shim_status(bin_dir, executable=executable)


def uninstall_cli_shim(bin_dir: Path) -> CliShimStatus:
    status = cli_shim_status(bin_dir)
    if status.installed and not status.managed:
        raise AgentAccessError(
            "cli_conflict", f"{status.path} was not installed by knowlet; leaving it alone"
        )
    if status.installed:
        (bin_dir / SHIM_NAME).unlink()
    return cli_shim_status(bin_dir)


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return a.expanduser().resolve() == b.expanduser().resolve()
    except OSError:
        return False


def _first_on_path(name: str, dirs: list[str]) -> Path | None:
    for d in dirs:
        candidate = Path(d).expanduser() / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


_PATH_CACHE: tuple[float, list[str] | None] | None = None
_PATH_CACHE_SECONDS = 30.0


def login_shell_path() -> list[str] | None:
    """PATH as the user's terminal sees it. A GUI app's own PATH is the
    bare launchd one, so ask an interactive login shell. None if that
    fails. Cached briefly: shells with heavy rc files take a second."""
    global _PATH_CACHE
    now = time.monotonic()
    if _PATH_CACHE is not None and now - _PATH_CACHE[0] < _PATH_CACHE_SECONDS:
        return _PATH_CACHE[1]
    shell = os.environ.get("SHELL") or _passwd_shell() or "/bin/zsh"
    result: list[str] | None = None
    try:
        proc = subprocess.run(  # noqa: S603 — the user's own login shell
            [shell, "-ilc", 'printf "__KNOWLET_PATH__%s__END__" "$PATH"'],
            capture_output=True,
            text=True,
            timeout=8,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        m = re.search(r"__KNOWLET_PATH__(.*?)__END__", proc.stdout, re.DOTALL)
        if m:
            result = [d for d in m.group(1).split(":") if d]
    except (OSError, subprocess.SubprocessError):
        result = None
    _PATH_CACHE = (now, result)
    return result


def _passwd_shell() -> str | None:
    try:
        return pwd.getpwuid(os.getuid()).pw_shell or None
    except (KeyError, OSError):
        return None
