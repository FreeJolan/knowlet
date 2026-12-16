"""knowlet CLI — typer entrypoint.

This module is intentionally thin: app + sub-app registration, top-level
commands (`web` / `doctor` / `reindex` / `ls` / `chat`), the `_root`
callback, and the first-launch setup wizard. Each sub-app lives in its
own module under `knowlet.cli.*`; the chat REPL implementation lives in
`knowlet.cli.chat_repl`.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Annotated, Any

import click
import typer
from rich.markup import escape
from rich.panel import Panel
from rich.prompt import Prompt
from typer.core import TyperGroup

from knowlet import __version__
from knowlet.cli import agent as agent_cli
from knowlet.cli import backups as backups_cli
from knowlet.cli import capture as capture_cli
from knowlet.cli import cards as cards_cli
from knowlet.cli import config as config_cli
from knowlet.cli import digest as digest_cli
from knowlet.cli import drafts as drafts_cli
from knowlet.cli import events as events_cli
from knowlet.cli import graph as graph_cli
from knowlet.cli import mining as mining_cli
from knowlet.cli import notes as notes_cli
from knowlet.cli import quiz as quiz_cli
from knowlet.cli import sync as sync_cli
from knowlet.cli import tags as tags_cli
from knowlet.cli import user as user_cli
from knowlet.cli import vault as vault_cli
from knowlet.cli._common import (
    console,
    err_console,
    load_config_or_default,
    make_index,
    render_notes_table,
    resolve_vault_or_die,
)
from knowlet.cli._doctor import print_doctor, run_doctor_checks
from knowlet.cli._output import JsonOpt, emit, fail, json_mode, set_json_mode
from knowlet.cli._serialize import hit_json, note_row_json
from knowlet.cli.chat_repl import run_chat
from knowlet.config import (
    ConfigLoadError,
    KnowletConfig,
    VaultNotFoundError,
    config_path,
    find_vault,
    load_config,
    save_config,
)
from knowlet.core.digest_items import AmbiguousIdError
from knowlet.core.drafts import AmbiguousDraftIdError
from knowlet.core.embedding import make_backend
from knowlet.core.i18n import set_language, t
from knowlet.core.index import (
    Index,
    IndexDimensionMismatchError,
    delete_index_db,
    reindex_vault,
)
from knowlet.core.mining.task_store import AmbiguousTaskIdError
from knowlet.core.note_ops import folder_exists, list_note_rows, search_notes
from knowlet.core.vault import Vault

# Errors that describe a user-fixable situation (stale index after an
# embedding switch, an id prefix matching several entities). Any command
# can hit them; they get a one-line message instead of a traceback.
_USER_FACING_ERRORS: tuple[type[Exception], ...] = (
    IndexDimensionMismatchError,
    AmbiguousDraftIdError,
    AmbiguousIdError,
    AmbiguousTaskIdError,
)


class _KnowletGroup(TyperGroup):
    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except _USER_FACING_ERRORS as exc:
            code = (
                "index_mismatch"
                if isinstance(exc, IndexDimensionMismatchError)
                else ("ambiguous_id")
            )
            hint = (
                "run `knowlet reindex --rebuild`"
                if isinstance(exc, IndexDimensionMismatchError)
                else None
            )
            fail(code, str(exc), hint=hint, exit_code=2)
        except (click.exceptions.Exit, click.exceptions.Abort, click.ClickException):
            raise
        except Exception as exc:
            # ADR-0030 §2: in --json mode even a crash is a JSON error, so
            # an agent reading stderr gets something it can parse.
            if not json_mode():
                raise
            fail(
                "internal",
                f"{type(exc).__name__}: {exc}",
                hint="this is a knowlet bug; nothing was reported",
            )


app = typer.Typer(
    name="knowlet",
    help="A personal knowledge base that organizes itself.",
    no_args_is_help=False,
    add_completion=False,
    cls=_KnowletGroup,
)
app.add_typer(vault_cli.app, name="vault")
app.add_typer(config_cli.app, name="config")
app.add_typer(user_cli.app, name="user")
app.add_typer(cards_cli.app, name="cards")
app.add_typer(digest_cli.app, name="digest")
app.add_typer(mining_cli.app, name="mining")
app.add_typer(drafts_cli.app, name="drafts")
app.add_typer(capture_cli.app, name="capture")
app.add_typer(notes_cli.app, name="notes")
app.add_typer(quiz_cli.app, name="quiz")
app.add_typer(tags_cli.app, name="tags")
app.add_typer(graph_cli.app, name="graph")
app.add_typer(events_cli.app, name="events")
app.add_typer(backups_cli.app, name="backups")
app.add_typer(sync_cli.app, name="sync")
app.add_typer(agent_cli.app, name="agent")

DESKTOP_PARENT_PID_ENV = "KNOWLET_DESKTOP_PARENT_PID"
# uvicorn stops waiting for in-flight responses (a streaming chat turn can
# run for minutes) after this long and moves on to the lifespan shutdown,
# where the push drainer / scheduler / runtime get to finish their writes.
WEB_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS = 5
# How long the desktop watchdog waits after asking for a graceful shutdown
# before it hard-exits. Must exceed the uvicorn timeout above plus the
# lifespan cleanup itself.
DESKTOP_SHUTDOWN_GRACE_SECONDS = 15.0


# ------------------------------------------------------------------ root


@app.callback(invoke_without_command=True)
def _root(
    ctx: typer.Context,
    version: Annotated[
        bool, typer.Option("--version", help="Show version and exit.", is_eager=True)
    ] = False,
) -> None:
    set_json_mode(False)
    if version:
        console.print(f"knowlet {__version__}")
        raise typer.Exit()
    # Every process the desktop app launches (the `web` sidecar, `sync
    # connect` waiting on OAuth, …) must end once the app is gone.
    _start_desktop_parent_watchdog_from_env()
    if ctx.invoked_subcommand is None:
        # Bare `knowlet` → drop into chat. Subcommands stay available via
        # `knowlet --help` / `knowlet <name>` for scripting and one-off ops.
        run_chat(save_after=False, ensure_ready=_ensure_ready_or_wizard)
        raise typer.Exit()


# ------------------------------------------------------------------ web


@app.command("web")
def web(
    host: Annotated[
        str,
        typer.Option("--host", help="Bind address. Default 127.0.0.1 (localhost only)."),
    ] = "127.0.0.1",
    port: Annotated[
        int,
        typer.Option("--port", help="Port. Default 8765."),
    ] = 8765,
) -> None:
    """Start the local web UI (http://127.0.0.1:8765 by default).

    Single-user, localhost-only. No auth. Reuses the same backend modules as
    the CLI — every UI action has a CLI mirror by design (see ADR-0008).
    """
    from knowlet.web.server import create_app

    # The app's backend: whatever the person does in the UI is theirs,
    # even if this server was started from inside an AI agent's shell.
    vault = resolve_vault_or_die(as_user=True)
    cfg = load_config_or_default(vault)

    try:
        import uvicorn
    except ImportError as exc:
        err_console.print(
            "[red]uvicorn is not installed. Reinstall knowlet to pull web deps.[/red]"
        )
        raise typer.Exit(code=2) from exc

    # Long-running process — make sure scheduler / mining / LLM errors land
    # somewhere the user can find them, even if they close the terminal.
    from knowlet._logging import configure_logging

    configure_logging(vault.root)

    fastapi_app = create_app(vault, cfg)

    console.print(
        Panel.fit(
            f"knowlet web · http://{escape(host)}:{port}\n"
            f"vault={escape(vault.root.name)}  model={escape(cfg.llm.model)}\n"
            f"Ctrl-C to stop.",
            title=f"knowlet {__version__}",
        )
    )
    uvicorn.run(
        fastapi_app,
        host=host,
        port=port,
        log_level="info",
        timeout_graceful_shutdown=WEB_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS,
    )


def _desktop_parent_pid_from_env() -> int | None:
    raw = os.environ.get(DESKTOP_PARENT_PID_ENV)
    if not raw:
        return None
    try:
        pid = int(raw)
    except ValueError:
        return None
    current_pid = os.getpid()
    if pid <= 0 or pid == current_pid:
        return None
    return pid


def _process_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _start_desktop_parent_watchdog_from_env(
    *,
    interval_seconds: float = 2.0,
    grace_seconds: float = DESKTOP_SHUTDOWN_GRACE_SECONDS,
) -> None:
    parent_pid = _desktop_parent_pid_from_env()
    if parent_pid is None:
        return

    def _watch() -> None:
        import logging

        log = logging.getLogger(__name__)
        while True:
            time.sleep(interval_seconds)
            if not _process_exists(parent_pid):
                log.warning(
                    "desktop parent process %s is gone; stopping knowlet",
                    parent_pid,
                )
                # In `web`, SIGTERM goes through uvicorn's handler, so the
                # lifespan shutdown (drainer.stop / scheduler / runtime.close)
                # runs; other commands have no handler and end right away.
                # The hard exit is only the backstop for a hung shutdown;
                # a clean one ends the process before the sleep returns.
                signal.raise_signal(signal.SIGTERM)
                time.sleep(grace_seconds)
                log.error(
                    "graceful shutdown did not finish within %.0fs; forcing exit",
                    grace_seconds,
                )
                os._exit(1)

    threading.Thread(
        target=_watch,
        name="knowlet-desktop-parent-watchdog",
        daemon=True,
    ).start()


# ------------------------------------------------------------------ ls / reindex


@app.command("ls")
def ls(
    recent: Annotated[
        bool,
        typer.Option("--recent", help="Sort by updated_at (default is created_at)."),
    ] = False,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max rows.")] = 20,
    show_all: Annotated[bool, typer.Option("--all", help="No row limit.")] = False,
    folder: Annotated[
        str | None,
        typer.Option(
            "--folder", help="Only notes directly in this folder ('' or '.' = top level)."
        ),
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """List Notes in the current vault (newest first)."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    clean_folder = None if folder is None else folder.strip().strip("/").removeprefix(".")
    try:
        if clean_folder and not folder_exists(vault, clean_folder):
            fail("not_found", f"folder not found: {clean_folder}")
        rows = list_note_rows(
            vault,
            idx,
            folder=clean_folder,
            limit=None if show_all else limit,
            order="updated_at" if recent else "created_at",
        )
    finally:
        idx.close()
    if as_json:
        emit([note_row_json(r) for r in rows])
        return
    if not rows:
        console.print("[dim]no notes yet — start a chat and use :save[/dim]")
        return
    render_notes_table(rows, recent=recent)


@app.command("search")
def search(
    query: Annotated[str, typer.Argument(help="What to look for, in any language.")],
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max hits (1-50).")] = 10,
    as_json: JsonOpt = False,
) -> None:
    """Search Notes (keyword + semantic). Hits carry full note ids."""
    from rich.table import Table

    set_json_mode(as_json)
    if not query.strip():
        fail("invalid_input", "query is empty")
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        hits = search_notes(
            vault, idx, query, top_k=max(1, min(50, limit)), rrf_k=cfg.retrieval.rrf_k
        )
    finally:
        idx.close()
    if as_json:
        emit([hit_json(h) for h in hits])
        return
    if not hits:
        console.print("[dim]no matching notes[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("id", style="dim", no_wrap=True)
    table.add_column("title")
    table.add_column("folder", style="cyan")
    table.add_column("snippet", style="dim")
    for h in hits:
        snippet = " ".join(h.snippet.split())
        table.add_row(h.id, escape(h.title), escape(h.folder), escape(snippet[:120]))
    console.print(table)


@app.command("reindex")
def reindex(
    rebuild: Annotated[
        bool,
        typer.Option(
            "--rebuild",
            help="Drop the index DB and rebuild from disk. Use after switching embedding models.",
        ),
    ] = False,
) -> None:
    """Rebuild the index from on-disk Notes."""
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    if rebuild and vault.db_path.exists():
        delete_index_db(vault.db_path)
        console.print(f"[dim]dropped {escape(str(vault.db_path))}[/dim]")
    backend = make_backend(cfg.embedding.backend, cfg.embedding.model, cfg.embedding.dim)
    if backend.dim != cfg.embedding.dim:
        cfg.embedding.dim = backend.dim
        save_config(vault.root, cfg)
    result = reindex_vault(
        vault.root,
        vault.db_path,
        backend,
        chunk_size=cfg.retrieval.chunk_size,
        chunk_overlap=cfg.retrieval.chunk_overlap,
        note_paths=list(vault.iter_note_paths()),
        vault=vault,
    )
    console.print(
        f"reindex done: {result.changed} updated, {result.deleted} removed, "
        f"{result.unchanged} unchanged"
    )
    for path, old_id, new_id in result.reassigned:
        console.print(
            f"[yellow]{escape(str(path))} duplicated note {old_id}; gave it its own id {new_id}"
            "[/yellow]",
            soft_wrap=True,
        )
    if result.skipped:
        # Exit non-zero: these notes are not (re)indexed and scripts
        # running `knowlet reindex` must notice.
        err_console.print(f"[red]{len(result.skipped)} note(s) could not be read:[/red]")
        for path, reason in result.skipped:
            err_console.print(f"  {escape(str(path))}: {escape(reason)}", soft_wrap=True)
        raise typer.Exit(code=1)


# ------------------------------------------------------------------ doctor


@app.command("doctor")
def doctor(
    skip_llm: Annotated[
        bool,
        typer.Option("--skip-llm", help="Don't call the LLM endpoint."),
    ] = False,
    skip_embedding: Annotated[
        bool,
        typer.Option("--skip-embedding", help="Don't load the embedding backend."),
    ] = False,
) -> None:
    """Smoke-test the configured vault + LLM endpoint + embedding stack.

    Useful when wiring up an OpenAI-compatible wrapper around Codex /
    Ollama / etc. — confirms that knowlet can speak to the proxy and
    that tool-calling works.
    """
    try:
        vault_root = find_vault()
    except VaultNotFoundError as exc:
        print_doctor([("fail", "vault", str(exc))])
        raise typer.Exit(code=1) from exc
    vault = Vault(vault_root)
    try:
        cfg = load_config(vault.root)
    except ConfigLoadError as exc:
        # Every other check needs the config; report this one as the failure.
        print_doctor([("ok", "vault", str(vault.root)), ("fail", "config file", str(exc))])
        raise typer.Exit(code=1) from exc
    set_language(cfg.general.language)
    results = run_doctor_checks(vault, cfg, skip_llm=skip_llm, skip_embedding=skip_embedding)
    print_doctor(results)
    if any(r[0] == "fail" for r in results):
        raise typer.Exit(code=1)


# ------------------------------------------------------------------ chat


@app.command("chat")
def chat(
    save_after: Annotated[
        bool,
        typer.Option(
            "--save-after",
            help="After exit, prompt to sediment the conversation into a Note.",
        ),
    ] = False,
) -> None:
    """Start an interactive chat REPL backed by the vault."""
    run_chat(save_after=save_after, ensure_ready=_ensure_ready_or_wizard)


# ------------------------------------------------------------------ discuss


def _resolve_note_arg(index: Index, note: str) -> dict[str, Any]:
    """Resolve the ``note`` argument of ``discuss`` / ``check-note``: an
    exact id, a unique id prefix (``ls`` prints 8-char prefixes), else the
    most recently updated note whose title contains it (case-insensitive)."""
    meta = index.get_note_meta(note)
    if meta is not None:
        return meta
    rows = index.list_notes(limit=None, order="updated_at")
    needle = note.strip()
    id_hits = [r for r in rows if needle and r["id"].startswith(needle)]
    if len(id_hits) > 1:
        err_console.print(
            f"[red]ambiguous prefix {escape(repr(needle))} matches {len(id_hits)} notes; "
            "pass a longer id:[/red]"
        )
        for row in sorted(id_hits, key=lambda r: r["id"]):
            err_console.print(f"  · {row['id']}  {escape(row.get('title') or '')}")
        raise typer.Exit(code=2)
    if id_hits:
        return index.get_note_meta(id_hits[0]["id"]) or id_hits[0]
    hits = [r for r in rows if note.lower() in (r.get("title") or "").lower()]
    if not hits:
        err_console.print(f"[red]no note matching {escape(repr(note))}[/red]")
        raise typer.Exit(code=1)
    return hits[0]


@app.command("discuss")
def discuss(
    note: Annotated[str, typer.Argument(help="Note id, or a case-insensitive title substring.")],
    message: Annotated[
        str | None,
        typer.Argument(help="Your message. Omit to drop into an interactive loop."),
    ] = None,
) -> None:
    """Discuss a note with the AI, grounded in its content (Stage 4 P1).

    This is the **no-UI verification path** for the discussion experience:
    it drives the SAME grounded session + real LLM the web pane uses, so
    it catches provider-specific behavior (e.g. a proxy that drops system
    messages) that stub-based pytest can't — exercise this against a real
    model whenever the grounding / stance / prompt-assembly changes.
    """
    from knowlet.chat.bootstrap import bootstrap_chat
    from knowlet.chat.note_chat import (
        build_grounded_turn,
        build_note_chat_session,
    )
    from knowlet.core.events import (
        ErrorEvent,
        ReplyChunkEvent,
        ToolCallEvent,
        ToolResultEvent,
        TurnDoneEvent,
    )

    vault, cfg = _ensure_ready_or_wizard()
    runtime, _ = bootstrap_chat(vault, cfg)
    try:
        meta = _resolve_note_arg(runtime.index, note)
        path = runtime.vault.resolve_note_path_from_index(meta["path"])
        note_obj = runtime.vault.read_note(path)
        console.print(f"[dim]discussing: {escape(note_obj.title)}[/dim]")

        history: list[dict[str, str]] = []

        def one_turn(text: str) -> None:
            # Mirrors the web pane: fresh session seeded with prior clean
            # turns for conversation memory (A6); grounding + tone ride in
            # the current grounded turn.
            session = build_note_chat_session(
                llm=runtime.session.llm,
                registry=runtime.session.registry,
                ctx=runtime.session.ctx,
                current_note_id=note_obj.id,
            )
            session.history.extend(history)
            grounded = build_grounded_turn(note_obj, text)
            parts: list[str] = []
            for ev in session.user_turn_stream(grounded):
                if isinstance(ev, ReplyChunkEvent):
                    parts.append(ev.text)
                    print(ev.text, end="", flush=True)
                elif isinstance(ev, ToolCallEvent):
                    args_preview = json.dumps(ev.arguments, ensure_ascii=False)[:120]
                    console.print(f"[dim]· {escape(ev.name)}({escape(args_preview)})[/dim]")
                elif isinstance(ev, ToolResultEvent):
                    if isinstance(ev.payload, dict) and "error" in ev.payload:
                        error = escape(str(ev.payload["error"]))
                        console.print(f"[dim]  → {escape(ev.name)} error: {error}[/dim]")
                    else:
                        count = ev.payload.get("count") if isinstance(ev.payload, dict) else None
                        tail = f" ({count} hits)" if count is not None else ""
                        console.print(f"[dim]  → {escape(ev.name)}{escape(tail)}[/dim]")
                elif isinstance(ev, TurnDoneEvent):
                    if ev.final_text and not parts:
                        parts.append(ev.final_text)
                        print(ev.final_text, end="", flush=True)
                elif isinstance(ev, ErrorEvent):
                    err_console.print(f"\n[red]error: {escape(ev.message)}[/red]")
            print()  # newline after the turn
            history.append({"role": "user", "content": text})
            history.append({"role": "assistant", "content": "".join(parts)})

        if message is not None:
            one_turn(message)
        else:
            console.print("[dim]type a message (empty line / Ctrl-D to quit)[/dim]")
            while True:
                try:
                    line = Prompt.ask("[bold]你[/bold]")
                except (EOFError, KeyboardInterrupt):
                    break
                if not line.strip():
                    break
                one_turn(line)
    finally:
        runtime.close()


# ------------------------------------------------------------------ check-note


@app.command("check-note")
def check_note_cmd(
    note: Annotated[str, typer.Argument(help="Note id, or a case-insensitive title substring.")],
    standard_answer: Annotated[
        str,
        typer.Option(
            "--standard",
            "-s",
            help="Standard answer / key to check the note against.",
        ),
    ] = "",
    standard_file: Annotated[
        Path | None,
        typer.Option(
            "--standard-file",
            help="Read the standard answer / key from a text file.",
        ),
    ] = None,
    instruction: Annotated[
        str,
        typer.Option("--instruction", "-i", help="Extra checking instruction."),
    ] = "",
) -> None:
    """Check one note for mistakes / omissions without editing it (Stage D)."""
    from knowlet.chat.bootstrap import bootstrap_chat
    from knowlet.chat.note_check import check_note

    vault, cfg = _ensure_ready_or_wizard()
    runtime, _ = bootstrap_chat(vault, cfg)
    try:
        meta = _resolve_note_arg(runtime.index, note)
        path = runtime.vault.resolve_note_path_from_index(meta["path"])
        note_obj = runtime.vault.read_note(path)

        standard = standard_answer
        if standard_file is not None:
            try:
                standard = standard_file.read_text(encoding="utf-8")
            except OSError as exc:
                err_console.print(f"[red]cannot read standard file: {escape(str(exc))}[/red]")
                raise typer.Exit(code=1) from exc

        console.print(f"[dim]checking: {escape(note_obj.title)}[/dim]")
        report = check_note(
            llm=runtime.session.llm,
            note=note_obj,
            standard_answer=standard,
            instruction=instruction,
        )
        console.print(f"[bold]{escape(report.summary)}[/bold]")
        if not report.findings:
            console.print("[green]no concrete issues found[/green]")
            return
        for idx, finding in enumerate(report.findings, start=1):
            location = (
                f"paragraph {finding.paragraph}" if finding.paragraph is not None else "paragraph ?"
            )
            console.print(
                Panel.fit(
                    f"[bold]{escape(finding.finding)}[/bold]\n\n"
                    f"[dim]{location} · {escape(finding.severity)} · "
                    f"confidence {finding.confidence:.2f}[/dim]\n"
                    f"[italic]{escape(finding.quote)}[/italic]\n\n"
                    f"{escape(finding.why)}\n\n"
                    f"[cyan]suggestion[/cyan]: {escape(finding.suggestion)}\n"
                    f"[cyan]diff instruction[/cyan]: {escape(finding.fix_instruction)}",
                    title=f"finding {idx}",
                )
            )
    finally:
        runtime.close()


# ------------------------------------------------------------------ setup wizard


def _ensure_ready_or_wizard() -> tuple[Vault, KnowletConfig]:
    """Find the vault and verify config; if anything is missing, walk through
    setup interactively. Returns (vault, cfg) ready for `bootstrap_chat`."""
    import os

    try:
        vault_root = find_vault()
    except VaultNotFoundError:
        cwd = Path.cwd().resolve()
        console.print(
            Panel.fit(
                t("vault.notfound", cwd=str(cwd)),
                title=t("vault.welcome.title"),
            )
        )
        proceed = Prompt.ask(t("vault.init.prompt"), choices=["y", "n"], default="y")
        if proceed != "y":
            raise typer.Exit(code=0) from None
        target = Path(Prompt.ask(t("vault.dir.prompt"), default=str(cwd))).expanduser().resolve()
        target.mkdir(parents=True, exist_ok=True)
        vault = Vault(target)
        vault.init_layout()
        save_config(vault.root, KnowletConfig())
        os.environ["KNOWLET_VAULT"] = str(vault.root)
        vault_root = vault.root
        console.print(f"[green]{t('vault.created', root=str(vault.root))}[/green]\n")

    # Phase 2 E — chat → sediment → note write goes through this
    # Vault, so attach both audit log (4.B) and backup store (4.E).
    from knowlet.core.audit_log import AuditEventStore
    from knowlet.core.backups import BackupStore

    vault = Vault(
        vault_root,
        audit_log=AuditEventStore(vault_root),
        backups=BackupStore(vault_root),
    )
    cfg = load_config_or_default(vault)
    if not cfg.llm.api_key:
        console.print(
            Panel.fit(
                t("config.llm_setup.intro"),
                title=t("config.llm_setup.title"),
            )
        )
        cfg.llm.base_url = Prompt.ask(t("config.base_url.prompt"), default=cfg.llm.base_url)
        cfg.llm.model = Prompt.ask(t("config.model.prompt"), default=cfg.llm.model)
        api_key = Prompt.ask(t("config.api_key.prompt"), password=True)
        if api_key:
            cfg.llm.api_key = api_key
        save_config(vault.root, cfg)
        console.print(f"[green]{t('config.saved', path=str(config_path(vault.root)))}[/green]\n")
    return vault, cfg


if __name__ == "__main__":  # pragma: no cover
    sys.exit(app())
