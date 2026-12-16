"""`knowlet drafts` — review AI-extracted drafts before they become Notes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

import typer
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from knowlet.cli._common import (
    AgentOpt,
    console,
    err_console,
    load_config_or_default,
    resolve_vault_or_die,
)
from knowlet.cli._output import JsonOpt, emit, fail, set_json_mode
from knowlet.cli._serialize import draft_json, read_text_arg
from knowlet.cli._sync_marks import mark_dirty
from knowlet.cli.mining import exit_on_ambiguous_id
from knowlet.core.note import NOTE_KINDS

if TYPE_CHECKING:
    from knowlet.core.drafts import Draft, DraftStore

app = typer.Typer(
    help="Drafts pending review (AI-extracted or saved for later).", no_args_is_help=True
)


def _get_draft(store: DraftStore, draft_id: str) -> Draft:
    with exit_on_ambiguous_id():
        d = store.get(draft_id)
    if d is None:
        fail("not_found", f"draft not found: {draft_id}")
    return d


@app.command("new")
def drafts_new(
    title: Annotated[str, typer.Option("--title", "-t", help="Draft title.")],
    body: Annotated[str | None, typer.Option("--body", help="Draft body (Markdown).")] = None,
    body_file: Annotated[
        str | None,
        typer.Option("--body-file", help="Read the body from a file ('-' = stdin)."),
    ] = None,
    tag: Annotated[list[str] | None, typer.Option("--tag", help="Tag (repeatable).")] = None,
    kind: Annotated[
        str, typer.Option("--kind", help="knowledge (default) or reference.")
    ] = "knowledge",
    folder: Annotated[
        str | None, typer.Option("--folder", help="Folder the note should land in.")
    ] = None,
    source: Annotated[
        str | None, typer.Option("--source", help="Where the content came from.")
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Save content as a draft for the user to review in the app later."""
    from knowlet.core.drafts import Draft, DraftStore

    set_json_mode(as_json)
    if not title.strip():
        fail("invalid_input", "title is empty")
    if kind not in NOTE_KINDS:
        fail("invalid_input", f"invalid kind {kind!r} (must be one of {', '.join(NOTE_KINDS)})")
    text = read_text_arg(body, body_file, what="body") or ""
    vault = resolve_vault_or_die()
    store = DraftStore(vault.drafts_dir)
    draft = Draft(
        title=title.strip(),
        body=text,
        tags=[t.strip() for t in (tag or []) if t.strip()],
        kind=kind,  # type: ignore[arg-type]
        folder=(folder or "").strip().strip("/") or None,
        source=source or None,
    )
    path = store.save(draft)
    if as_json:
        emit(draft_json(draft, body=True))
    else:
        console.print(f"[green]draft saved[/green] {draft.id} → {escape(str(path))}")


@app.command("list")
def drafts_list(as_json: JsonOpt = False) -> None:
    """List drafts pending review."""
    from knowlet.core.drafts import DraftStore

    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    store = DraftStore(vault.drafts_dir)
    drafts = store.all_drafts()
    if as_json:
        emit([draft_json(d) for d in drafts])
        return
    if not drafts:
        console.print("[dim]no drafts pending — your inbox is empty[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("id", style="dim", no_wrap=True)
    table.add_column("title")
    table.add_column("source", style="cyan", overflow="fold")
    table.add_column("when", style="dim")
    for d in drafts:
        table.add_row(d.id[:8] + "…", escape(d.title), escape((d.source or "")[:60]), d.created_at)
    console.print(table)


@app.command("show")
def drafts_show(
    draft_id: Annotated[str, typer.Argument(help="Draft id (or 8-char prefix).")],
    as_json: JsonOpt = False,
) -> None:
    """Print a draft's full body."""
    from knowlet.core.drafts import DraftStore

    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    store = DraftStore(vault.drafts_dir)
    d = _get_draft(store, draft_id)
    if as_json:
        emit(draft_json(d, body=True))
        return
    console.print(Panel(Markdown(d.body), title=escape(d.title)))
    console.print(
        f"[dim]source: {escape(d.source or '—')}  ·  task: {escape(d.task_id or '—')}  ·  "
        f"tags: {escape(', '.join(d.tags) or '—')}[/dim]"
    )


@app.command("approve")
def drafts_approve(
    draft_id: Annotated[str, typer.Argument(help="Draft id (or 8-char prefix).")],
    agent: AgentOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Promote a draft to a Note and remove it from drafts/."""
    set_json_mode(as_json)
    _draft_approve_or_reject(draft_id, approve=True, agent=agent, as_json=as_json)


@app.command("commit")
def drafts_commit(
    draft_id: Annotated[str, typer.Argument(help="Draft id (or 8-char prefix).")],
    agent: AgentOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Alias for approve: commit a reviewed draft as a formal Note."""
    set_json_mode(as_json)
    _draft_approve_or_reject(draft_id, approve=True, agent=agent, as_json=as_json)


@app.command("reject")
def drafts_reject(
    draft_id: Annotated[str, typer.Argument(help="Draft id (or 8-char prefix).")],
    as_json: JsonOpt = False,
) -> None:
    """Reject a draft: move it to `drafts/.archive/` (recoverable)."""
    set_json_mode(as_json)
    _draft_approve_or_reject(draft_id, approve=False, as_json=as_json)


@app.command("accept-diff")
def drafts_accept_diff(
    draft_id: Annotated[str, typer.Argument(help="Draft id (or 8-char prefix).")],
) -> None:
    """Accept the pending diff on a draft without committing it."""
    from knowlet.core.draft_flow import DraftFlowError, accept_draft_diff
    from knowlet.core.drafts import DraftStore

    vault = resolve_vault_or_die()
    store = DraftStore(vault.drafts_dir)
    try:
        with exit_on_ambiguous_id():
            draft = accept_draft_diff(store, draft_id)
    except KeyError:
        err_console.print(f"[red]draft not found:[/red] {escape(draft_id)}")
        raise typer.Exit(code=1) from None
    except DraftFlowError as exc:
        err_console.print(f"[red]cannot accept diff:[/red] {escape(str(exc))}")
        raise typer.Exit(code=1) from None
    console.print(f"[green]accepted diff[/green] {draft.id[:8]}…")


@app.command("reject-diff")
def drafts_reject_diff(
    draft_id: Annotated[str, typer.Argument(help="Draft id (or 8-char prefix).")],
) -> None:
    """Reject the pending diff on a draft without deleting it."""
    from knowlet.core.draft_flow import reject_draft_diff
    from knowlet.core.drafts import DraftStore

    vault = resolve_vault_or_die()
    store = DraftStore(vault.drafts_dir)
    try:
        with exit_on_ambiguous_id():
            draft = reject_draft_diff(store, draft_id)
    except KeyError:
        err_console.print(f"[red]draft not found:[/red] {escape(draft_id)}")
        raise typer.Exit(code=1) from None
    console.print(f"[green]rejected diff[/green] {draft.id[:8]}…")


@app.command("edit")
def drafts_edit(
    draft_id: Annotated[str, typer.Argument(help="Draft id (or 8-char prefix).")],
) -> None:
    """Open the draft file in $EDITOR (or $VISUAL).

    Edits the markdown file directly — frontmatter + body. After the
    editor exits the file is left as the user saved it; knowlet picks
    up the new title / body on the next list / show / approve. Use
    when capture's AI extraction needs refining before approve."""
    import subprocess

    from knowlet.core.drafts import DraftStore
    from knowlet.core.editor import editor_command

    vault = resolve_vault_or_die()
    store = DraftStore(vault.drafts_dir)
    with exit_on_ambiguous_id():
        d = store.get(draft_id)
    if d is None or d.path is None:
        err_console.print(f"[red]draft not found:[/red] {escape(draft_id)}")
        raise typer.Exit(code=1)
    argv = editor_command(d.path, env_vars=("VISUAL", "EDITOR"))
    try:
        # User-controlled by design: this command explicitly opens the user's editor.
        subprocess.run(argv, check=False)  # noqa: S603
    except OSError as exc:
        err_console.print(
            f"[red]editor failed:[/red] {escape(str(exc))} — set $VISUAL / $EDITOR to a "
            "working editor."
        )
        raise typer.Exit(code=2) from exc
    console.print(f"[dim]edited (saved as-is):[/dim] {escape(str(d.path))}")


@app.command("kind")
def drafts_kind(
    draft_id: Annotated[str, typer.Argument(help="Draft id (or 8-char prefix).")],
    kind: Annotated[
        str,
        typer.Argument(help="New kind: 'knowledge' or 'reference'."),
    ],
) -> None:
    """Change a draft's kind (knowledge / reference).

    Web UI mirror per ADR-0029 §4.5 — every backend capability the
    UI exposes should be reachable from CLI too."""
    from knowlet.core.drafts import DraftStore

    if kind not in ("knowledge", "reference"):
        err_console.print(
            f"[red]invalid kind:[/red] {escape(repr(kind))} (must be 'knowledge' or 'reference')"
        )
        raise typer.Exit(code=1)
    vault = resolve_vault_or_die()
    store = DraftStore(vault.drafts_dir)
    with exit_on_ambiguous_id():
        d = store.get(draft_id)
    if d is None:
        err_console.print(f"[red]draft not found:[/red] {escape(draft_id)}")
        raise typer.Exit(code=1)
    d.kind = kind  # type: ignore[assignment]
    store.save(d)
    console.print(f"[green]kind set:[/green] {d.id[:8]}… → {kind}")


def _draft_approve_or_reject(
    draft_id: str, *, approve: bool, agent: str | None = None, as_json: bool = False
) -> None:
    from knowlet.core.digest_items import RawInfoStore
    from knowlet.core.draft_flow import DraftFlowError, commit_note_draft
    from knowlet.core.drafts import DraftStore
    from knowlet.core.embedding import make_backend
    from knowlet.core.index import Index

    vault = resolve_vault_or_die(agent=agent)
    cfg = load_config_or_default(vault)
    store = DraftStore(vault.drafts_dir)
    draft = _get_draft(store, draft_id)
    if not approve:
        try:
            archived = store.archive_draft(draft.id)
        except KeyError:
            fail("not_found", f"draft not found: {draft_id}")
        if as_json:
            emit({"id": draft.id, "archived_to": str(archived)})
            return
        console.print(
            f"[green]rejected[/green] {draft.id[:8]}… [dim](archived → {escape(str(archived))})[/dim]"
        )
        return
    backend = make_backend(cfg.embedding.backend, cfg.embedding.model, cfg.embedding.dim)
    idx = Index(vault.db_path, backend)
    idx.connect()
    try:
        result = commit_note_draft(
            vault=vault,
            index=idx,
            config=cfg,
            drafts=store,
            draft_id=draft.id,
            raw_infos=RawInfoStore(vault.digest_items_dir),
        )
    except DraftFlowError as exc:
        fail(
            "invalid_input",
            str(exc),
            human=f"[red]cannot approve draft:[/red] {escape(str(exc))}",
        )
    finally:
        idx.close()
    mark_dirty(vault.root, [result.note_id])
    if as_json:
        emit(
            {
                "draft_id": result.draft_id,
                "note_id": result.note_id,
                "title": result.title,
                "path": str(result.path),
            }
        )
    else:
        console.print(f"[green]approved[/green] → {escape(str(result.path))}")
