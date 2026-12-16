"""Shared CLI helpers used by every sub-app.

Anything that more than one CLI module needs lives here: vault discovery,
config loading, the index factory, console singletons, etc. Sub-apps
import from here; this module imports nothing from `knowlet.cli.*` to
avoid cycles.
"""

from __future__ import annotations

import os
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape

from knowlet.config import (
    ConfigLoadError,
    KnowletConfig,
    VaultNotFoundError,
    find_vault,
    load_config,
    save_config,
)
from knowlet.core.embedding import make_backend
from knowlet.core.i18n import set_language
from knowlet.core.index import Index
from knowlet.core.vault import Vault

console = Console()
err_console = Console(stderr=True)


AGENT_ENV = "KNOWLET_AGENT"

AgentOpt = Annotated[
    str | None,
    typer.Option(
        "--agent",
        help=(
            "Name of the AI agent making this change (e.g. claude-code). Marks the "
            f"note as agent-written. Defaults to ${AGENT_ENV}, or claude-code when run "
            "inside Claude Code."
        ),
    ),
]


def resolve_agent(explicit: str | None = None) -> str | None:
    """Which external agent is running this command, if any (ADR-0030 §3):
    ``--agent`` > ``$KNOWLET_AGENT`` > auto-detection."""
    for candidate in (explicit, os.environ.get(AGENT_ENV)):
        if candidate and candidate.strip():
            return candidate.strip()
    if os.environ.get("CLAUDECODE") == "1":
        return "claude-code"
    return None


def resolve_vault_or_die(*, agent: str | None = None, as_user: bool = False) -> Vault:
    """Open the vault this command runs against. Writes are attributed to
    ``agent`` / the detected agent, or always to the user when
    ``as_user`` (the app's own backend)."""
    from knowlet.cli._output import EXIT_UNUSABLE, fail

    try:
        root = find_vault()
    except VaultNotFoundError as exc:
        fail(
            "vault_not_found",
            str(exc),
            hint=(
                "open a vault in the Knowlet app once, run inside a vault, "
                "or set KNOWLET_VAULT=/path/to/vault"
            ),
            exit_code=EXIT_UNUSABLE,
        )
    # Phase 2 E — every vault gets the audit log (Slice 4.B) and
    # backup store (Slice 4.E) attached. Producer methods emit
    # through them automatically. Local imports dodge a circular
    # import cycle (audit_log / backups → note → ...).
    from knowlet.core.audit_log import AuditEventStore
    from knowlet.core.backups import BackupStore

    return Vault(
        root,
        audit_log=AuditEventStore(root),
        backups=BackupStore(root),
        agent=None if as_user else resolve_agent(agent),
    )


def print_config_error(exc: ConfigLoadError) -> None:
    # soft_wrap: no hard breaks inside the path — the desktop app shows
    # this verbatim from the backend log tail.
    err_console.print(
        f"[red]cannot load config file[/red] {escape(str(exc.path))}\n"
        f"  {escape(exc.problem)}\n"
        "[dim]fix the file by hand, or move it aside and run `knowlet config init`.[/dim]",
        soft_wrap=True,
    )


def load_config_or_default(vault: Vault) -> KnowletConfig:
    from knowlet.cli._output import EXIT_UNUSABLE, fail, json_mode

    try:
        cfg = load_config(vault.root)
    except ConfigLoadError as exc:
        if json_mode():
            fail(
                "config_error",
                f"cannot load config file {exc.path}: {exc.problem}",
                hint="fix the file by hand, or move it aside and run `knowlet config init`",
                exit_code=EXIT_UNUSABLE,
            )
        print_config_error(exc)
        raise typer.Exit(code=2) from exc
    # Activate the configured UI language for everything downstream.
    set_language(cfg.general.language)
    return cfg


def make_index(vault: Vault, cfg: KnowletConfig) -> Index:
    backend = make_backend(cfg.embedding.backend, cfg.embedding.model, cfg.embedding.dim)
    idx = Index(vault.db_path, backend)
    idx.connect()
    # Sync dim into config if backend reports something different.
    real_dim = backend.dim
    if real_dim != cfg.embedding.dim:
        cfg.embedding.dim = real_dim
        save_config(vault.root, cfg)
    return idx


def mask(value: str, keep: int = 4) -> str:
    if not value:
        return ""
    if len(value) <= keep:
        return "*" * len(value)
    return value[:keep] + "*" * (len(value) - keep)


def render_notes_table(rows: list[dict[str, Any]], recent: bool) -> None:
    """Render a Notes listing. Used by `knowlet ls` and the chat REPL `:ls`."""
    from rich.table import Table

    if not rows:
        console.print("[dim]no notes yet[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("id", style="dim", no_wrap=True)
    table.add_column("title")
    table.add_column("tags", style="cyan")
    table.add_column("updated_at" if recent else "created_at", style="dim")
    for r in rows:
        table.add_row(
            r["id"][:8] + "…",
            escape(r["title"]),
            escape(", ".join(r["tags"])),
            r["updated_at"] if recent else r["created_at"],
        )
    console.print(table)
