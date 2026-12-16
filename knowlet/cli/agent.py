"""`knowlet agent` — set up external AI agents (Claude Code, Codex,
Antigravity, …) to use knowlet through this CLI (ADR-0030).

CLI mirror of Settings → Agents in the desktop app."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

from knowlet.cli._common import console
from knowlet.cli._output import JsonOpt, emit, fail, set_json_mode
from knowlet.config import default_desktop_recent_vaults_path, desktop_recent_vaults_path
from knowlet.core import agent_access
from knowlet.core.agent_access import AgentAccessError

app = typer.Typer(
    help="Let external AI agents (Claude Code, Codex, Antigravity…) use knowlet.",
    no_args_is_help=True,
)

TargetOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--target",
        help="claude-code | agents | antigravity (repeatable). Default: every agent found.",
    ),
]


def _fail_access(exc: AgentAccessError) -> None:
    fail(exc.code, str(exc))


def _targets(targets: list[str] | None) -> list[str]:
    known = {t.id for t in agent_access.skill_targets()}
    chosen = targets or agent_access.default_skill_targets()
    unknown = [t for t in chosen if t not in known]
    if unknown:
        fail("invalid_input", f"unknown target(s): {', '.join(unknown)}; one of {sorted(known)}")
    return chosen


@app.command("status")
def agent_status(as_json: JsonOpt = False) -> None:
    """Where the knowlet skill is installed, and whether it is current."""
    set_json_mode(as_json)
    targets = agent_access.skill_status()
    exe = agent_access.desktop_cli_path()
    shim = agent_access.cli_shim_status(agent_access.default_bin_dir(), executable=exe)
    if as_json:
        emit({"skill_targets": [t.to_dict() for t in targets], "cli": shim.to_dict()})
        return
    for t in targets:
        if t.installed and not t.managed:
            state = "[yellow]another skill named knowlet is there[/yellow]"
        elif t.installed:
            state = "[green]installed[/green]" if t.up_to_date else "[yellow]outdated[/yellow]"
        else:
            state = "[dim]not installed[/dim]" + ("" if t.detected else " (agent not found)")
        console.print(f"{escape(t.label):28} {state}  [dim]{escape(t.path)}[/dim]")


@app.command("install")
def agent_install(targets: TargetOpt = None, as_json: JsonOpt = False) -> None:
    """Install (or update) the knowlet skill for AI agents."""
    set_json_mode(as_json)
    done = []
    for target_id in _targets(targets):
        try:
            done.append(agent_access.install_skill(target_id))
        except AgentAccessError as exc:
            _fail_access(exc)
    if as_json:
        emit({"installed": [t.to_dict() for t in done]})
        return
    for t in done:
        console.print(f"[green]installed[/green] {escape(t.label)} → {escape(t.path)}")


@app.command("uninstall")
def agent_uninstall(targets: TargetOpt = None, as_json: JsonOpt = False) -> None:
    """Remove the knowlet skill knowlet installed (never anyone else's)."""
    set_json_mode(as_json)
    chosen = targets or [t.id for t in agent_access.skill_status() if t.managed]
    done = []
    for target_id in _targets(chosen) if chosen else []:
        try:
            done.append(agent_access.uninstall_skill(target_id))
        except AgentAccessError as exc:
            _fail_access(exc)
    if as_json:
        emit({"uninstalled": [t.to_dict() for t in done]})
        return
    for t in done:
        console.print(f"[yellow]removed[/yellow] {escape(t.label)} ({escape(t.path)})")


@app.command("skill")
def agent_skill(
    file: Annotated[str, typer.Argument(help="Which file to print.")] = "SKILL.md",
) -> None:
    """Print the bundled skill, e.g. to paste into an agent by hand."""
    files = agent_access.bundled_skill_files()
    if file not in files:
        fail("not_found", f"no such skill file: {file}; one of {sorted(files)}")
    sys.stdout.write(files[file].decode("utf-8"))


@app.command("install-cli")
def agent_install_cli(
    bin_dir: Annotated[
        Path | None, typer.Option("--bin-dir", help="Where to put `knowlet` (~/.local/bin).")
    ] = None,
    executable: Annotated[
        Path | None,
        typer.Option("--executable", help="CLI to run (default: the desktop app's bundled one)."),
    ] = None,
    recent_vaults: Annotated[
        Path | None,
        typer.Option("--recent-vaults", help="Desktop app's recent-vault list to follow."),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Put a `knowlet` command on the PATH that runs the app's bundled CLI."""
    set_json_mode(as_json)
    exe = executable or agent_access.desktop_cli_path()
    if exe is None:
        fail("invalid_input", "pass --executable (no desktop app CLI path is known here)")
    try:
        status = agent_access.install_cli_shim(
            bin_dir or agent_access.default_bin_dir(),
            executable=exe,
            recent_vaults=recent_vaults
            or desktop_recent_vaults_path()
            or default_desktop_recent_vaults_path(),
        )
    except AgentAccessError as exc:
        _fail_access(exc)
    if as_json:
        emit(status.to_dict())
    else:
        console.print(f"[green]installed[/green] {escape(status.path)}")


@app.command("uninstall-cli")
def agent_uninstall_cli(
    bin_dir: Annotated[Path | None, typer.Option("--bin-dir")] = None,
    as_json: JsonOpt = False,
) -> None:
    """Remove the `knowlet` command knowlet installed."""
    set_json_mode(as_json)
    try:
        status = agent_access.uninstall_cli_shim(bin_dir or agent_access.default_bin_dir())
    except AgentAccessError as exc:
        _fail_access(exc)
    if as_json:
        emit(status.to_dict())
    else:
        console.print(f"[yellow]removed[/yellow] {escape(status.path)}")
