"""`knowlet notes` — read, write and organize Notes.

Reading / writing single notes (`show` / `new` / `update`) goes through
``knowlet.core.note_ops``, the same functions the web UI uses. Folder
and trash operations mirror `/api/folders`, `/api/trash` and
`/api/notes/{id}/move` (ADR-0008). Every command takes ``--json`` for
external agents (ADR-0030).
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer
from rich.markdown import Markdown
from rich.markup import escape
from rich.panel import Panel

from knowlet.cli._common import (
    AgentOpt,
    console,
    load_config_or_default,
    make_index,
    resolve_vault_or_die,
)
from knowlet.cli._output import (
    EXIT_UNUSABLE,
    JsonOpt,
    confirm_or_fail,
    emit,
    fail,
    set_json_mode,
)
from knowlet.cli._serialize import note_errors, note_json, read_text_arg
from knowlet.cli._sync_marks import mark_deleted, mark_dirty, mark_purged, mark_restored
from knowlet.core.backlinks import find_backlinks
from knowlet.core.index import Index
from knowlet.core.note import NOTE_KINDS, Note
from knowlet.core.note_ops import (
    create_note,
    list_folders,
    load_note,
    locate_note_file,
    resolve_note_meta,
    update_note,
)
from knowlet.core.vault import Vault

app = typer.Typer(help="Read, write and organize Notes.", no_args_is_help=True)


def _resolve_note_meta(idx: Index, note_id: str) -> dict[str, Any]:
    """Resolve a full note id or a unique id prefix to its index row.

    Exits on a miss, and on a prefix matching several notes: callers go
    on to trash / move whatever this returns, and list views only show
    8-char prefixes, which collide for notes created in the same second.
    """
    with note_errors():
        return resolve_note_meta(idx, note_id)


def _check_kind(kind: str | None) -> None:
    if kind is not None and kind not in NOTE_KINDS:
        fail("invalid_input", f"invalid kind {kind!r} (must be one of {', '.join(NOTE_KINDS)})")


def _print_note(vault: Vault, note: Note) -> None:
    meta = [f"id: {note.id}", f"folder: {vault.folder_of(note.path) if note.path else ''}"]
    if note.tags:
        meta.append("tags: " + ", ".join(note.tags))
    meta.append(f"updated: {note.updated_at}")
    console.print(Panel(Markdown(note.body or ""), title=escape(note.title)))
    console.print(f"[dim]{escape('  ·  '.join(meta))}[/dim]")


@app.command("show")
def notes_show(
    note_id: Annotated[str, typer.Argument(help="Note id (or unique prefix).")],
    as_json: JsonOpt = False,
) -> None:
    """Print one Note (title, metadata, body)."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        with note_errors():
            meta = resolve_note_meta(idx, note_id)
            note = load_note(vault, idx, meta["id"])
    finally:
        idx.close()
    if as_json:
        emit(note_json(vault, note))
    else:
        _print_note(vault, note)


@app.command("new")
def notes_new(
    title: Annotated[str, typer.Option("--title", "-t", help="Note title.")],
    body: Annotated[str | None, typer.Option("--body", help="Note body (Markdown).")] = None,
    body_file: Annotated[
        str | None,
        typer.Option("--body-file", help="Read the body from a file ('-' = stdin)."),
    ] = None,
    folder: Annotated[
        str, typer.Option("--folder", help="Folder under notes/ (created if missing).")
    ] = "",
    tag: Annotated[list[str] | None, typer.Option("--tag", help="Tag (repeatable).")] = None,
    kind: Annotated[
        str | None, typer.Option("--kind", help="knowledge (default) or reference.")
    ] = None,
    template: Annotated[
        str | None, typer.Option("--template", help="Template id to pre-fill the body.")
    ] = None,
    source: Annotated[
        str | None, typer.Option("--source", help="Where the content came from (URL…).")
    ] = None,
    agent: AgentOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Create a Note. It is indexed right away (searchable immediately)."""
    set_json_mode(as_json)
    _check_kind(kind)
    text = read_text_arg(body, body_file, what="body") or ""
    vault = resolve_vault_or_die(agent=agent)
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        with note_errors():
            note = create_note(
                vault,
                idx,
                cfg,
                title=title,
                body=text,
                tags=[t.strip() for t in (tag or []) if t.strip()],
                folder=folder.strip().strip("/") or None,
                kind=kind,  # type: ignore[arg-type]
                template_id=template,
                source=source,
            )
    finally:
        idx.close()
    mark_dirty(vault.root, [note.id])
    if as_json:
        emit(note_json(vault, note))
    else:
        console.print(f"[green]created[/green] {note.id} → {escape(str(note.path))}")


@app.command("update")
def notes_update(
    note_id: Annotated[str, typer.Argument(help="Note id (or unique prefix).")],
    title: Annotated[str | None, typer.Option("--title", "-t", help="New title.")] = None,
    body: Annotated[
        str | None, typer.Option("--body", help="Replace the body with this text.")
    ] = None,
    body_file: Annotated[
        str | None,
        typer.Option("--body-file", help="Replace the body from a file ('-' = stdin)."),
    ] = None,
    append: Annotated[
        str | None, typer.Option("--append", help="Append this text as a new paragraph.")
    ] = None,
    append_file: Annotated[
        str | None,
        typer.Option("--append-file", help="Append text from a file ('-' = stdin)."),
    ] = None,
    tag: Annotated[
        list[str] | None, typer.Option("--tag", help="Replace all tags (repeatable).")
    ] = None,
    add_tag: Annotated[
        list[str] | None, typer.Option("--add-tag", help="Add a tag (repeatable).")
    ] = None,
    remove_tag: Annotated[
        list[str] | None, typer.Option("--remove-tag", help="Remove a tag (repeatable).")
    ] = None,
    base_updated_at: Annotated[
        str | None,
        typer.Option(
            "--base-updated-at",
            help="updated_at of the copy you read; refuse to write if the note changed since.",
        ),
    ] = None,
    allow_empty: Annotated[
        bool, typer.Option("--allow-empty", help="Allow replacing the body with empty text.")
    ] = False,
    agent: AgentOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Edit a Note: replace or append to the body, retitle, retag.

    The previous version is backed up before it is overwritten."""
    set_json_mode(as_json)
    new_body = read_text_arg(body, body_file, what="body")
    addition = read_text_arg(append, append_file, what="append")
    # Empty input usually means a broken pipe or heredoc, not "erase it".
    if new_body is not None and not new_body.strip() and not allow_empty:
        fail(
            "invalid_input",
            "the new body is empty; nothing was changed",
            hint="pass --allow-empty to clear the body on purpose",
        )
    if addition is not None and not addition.strip():
        fail("invalid_input", "nothing to append; nothing was changed")
    vault = resolve_vault_or_die(agent=agent)
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        with note_errors():
            meta = resolve_note_meta(idx, note_id)
            note = update_note(
                vault,
                idx,
                cfg,
                meta["id"],
                title=title,
                body=new_body,
                append=addition,
                tags=[t.strip() for t in tag if t.strip()] if tag is not None else None,
                add_tags=[t.strip() for t in (add_tag or []) if t.strip()],
                remove_tags=[t.strip() for t in (remove_tag or []) if t.strip()],
                base_updated_at=base_updated_at,
                refuse_corrupted=True,
            )
    finally:
        idx.close()
    mark_dirty(vault.root, [note.id])
    if as_json:
        emit(note_json(vault, note))
    else:
        console.print(f"[green]updated[/green] {note.id} → {escape(str(note.path))}")


@app.command("folders")
def notes_folders(as_json: JsonOpt = False) -> None:
    """List folders under notes/ with how many notes each holds directly."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        folders = list_folders(vault, idx)
    finally:
        idx.close()
    if as_json:
        emit([{"path": f.path, "note_count": f.note_count} for f in folders])
        return
    if not folders:
        console.print("[dim]no folders yet[/dim]")
        return
    for f in folders:
        console.print(f"{escape(f.path)}  [dim]{f.note_count}[/dim]")


def _index_ids_by_path_under(vault: Vault, idx: Index, folder: Path) -> dict[Path, str]:
    """Index rows whose stored path lies under ``folder``, keyed by the
    resolved path. The index is the authority on which id a file was
    indexed under — filename stems are not (hand-named notes, trash
    collision suffixes)."""
    root = folder.resolve()
    out: dict[Path, str] = {}
    for row in idx.list_notes(limit=None):
        try:
            path = vault.resolve_note_path_from_index(row["path"]).resolve()
        except ValueError:
            continue
        if path.is_relative_to(root):
            out[path] = row["id"]
    return out


def _persist_folder_hint(vault: Vault, path: Path) -> Note | None:
    """Rewrite the note's ``folder`` frontmatter to match where it now
    lives (what the web move endpoints do), so a flat Drive appData
    restore rebuilds the same tree. Rewrites in place: the filename of a
    hand-named note must not change. Corrupted frontmatter is left
    byte-for-byte untouched. Returns the note, or None if unreadable."""
    try:
        note = vault.read_note(path)
    except (OSError, ValueError):
        return None
    if note.frontmatter_status == "corrupted":
        return note
    folder = vault.folder_of(path) or None
    if note.folder != folder:
        note.folder = folder
        note.path = path
        vault.write_note(note)
    return note


def _resync_moved_folder(vault: Vault, idx: Index, old_root: Path, new_root: Path) -> list[str]:
    """After a folder move / rename, point every moved note's index row
    at its new path (by real note id) and refresh its folder hint.
    Returns the ids of the moved notes."""
    old_ids = _index_ids_by_path_under(vault, idx, old_root)
    resolved_old_root = old_root.resolve()
    moved: list[str] = []
    for md in sorted(new_root.rglob("*.md")):
        if not md.is_file() or any(p.startswith(".") for p in md.relative_to(new_root).parts):
            continue
        rel = md.relative_to(new_root)
        note = _persist_folder_hint(vault, md)
        if note is not None and note.frontmatter_status != "corrupted":
            note_id = note.id
        else:
            note_id = old_ids.get(resolved_old_root / rel, md.stem)
        idx.update_note_path(note_id, str(md))
        moved.append(note_id)
    return moved


@app.command("delete")
def notes_delete(
    note_id: Annotated[str, typer.Argument(help="Note id (or 8-char prefix).")],
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip the confirmation prompt."),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Soft-delete a Note (move to `notes/.trash/`). Recoverable with `notes restore`."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        meta = _resolve_note_meta(idx, note_id)

        title = meta.get("title", "(untitled)")
        if not yes and not as_json:
            console.print(
                Panel.fit(
                    f"[bold]{escape(str(title))}[/bold]\n\n"
                    f"[dim]id: {escape(meta['id'])}[/dim]\n"
                    f"[dim]path: {escape(str(meta.get('path', '?')))}[/dim]",
                    title="confirm delete",
                )
            )
        if not confirm_or_fail("move to .trash?", yes=yes):
            console.print("[dim]cancelled[/dim]")
            return

        # Mirrors DELETE /api/notes/{id}: a file moved or removed outside
        # knowlet is found by id, and the stale index row goes either way.
        path: Path | None
        try:
            path = vault.resolve_note_path_from_index(meta["path"])
        except ValueError:
            path = None
        if path is None or not path.exists():
            path = vault.find_note_path_by_id(meta["id"])
        trashed: Path | None = None
        with vault.batched_events():
            if path is not None:
                try:
                    trashed = vault.trash_note(path)
                except FileNotFoundError:
                    trashed = None
            idx.delete_note(meta["id"])
        mark_deleted(vault.root, [meta["id"]])
        if as_json:
            emit(
                {
                    "id": meta["id"],
                    "title": title,
                    "trash_name": trashed.name if trashed is not None else None,
                }
            )
        elif trashed is None:
            console.print(
                f"[yellow]already missing on disk[/yellow]; removed {escape(meta['id'])} "
                "from the index"
            )
        else:
            console.print(f"[yellow]trashed[/yellow] → {escape(str(trashed))}")
    finally:
        idx.close()


@app.command("restore")
def notes_restore(
    name: Annotated[
        str,
        typer.Argument(
            help="Trashed file name (e.g. '01HX....md') or 8-char id prefix.",
        ),
    ],
    as_json: JsonOpt = False,
) -> None:
    """Restore a Note from `notes/.trash/` back to `notes/` (and re-index it)."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    # Find matching trashed file
    candidates = [
        p for p in vault.iter_trashed_paths() if p.stem.startswith(name) or p.name == name
    ]
    if not candidates:
        fail("not_found", f"no trashed note matches: {name}")
    if len(candidates) > 1:
        names = [p.name for p in candidates]
        fail(
            "ambiguous_id",
            f"{name!r} matches {len(candidates)} trashed files",
            exit_code=EXIT_UNUSABLE,
            candidates=names,
            human=f"[red]ambiguous prefix {escape(repr(name))} matches "
            f"{len(candidates)} files:[/red]\n" + "\n".join(f"  · {escape(n)}" for n in names),
        )

    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        with vault.batched_events():
            try:
                target = vault.restore_note(candidates[0])
            except FileExistsError as exc:
                fail("conflict", str(exc))
            restored = vault.read_note(target)
            idx.upsert_note(
                restored,
                chunk_size=cfg.retrieval.chunk_size,
                chunk_overlap=cfg.retrieval.chunk_overlap,
            )
    finally:
        idx.close()
    restored_id = restored.id if restored.frontmatter_status == "valid" else target.stem
    mark_restored(vault.root, [restored_id])
    if as_json:
        emit(note_json(vault, restored) | {"id": restored_id})
    else:
        console.print(f"[green]restored[/green] → {escape(str(target))}")


@app.command("trash")
def notes_trash(as_json: JsonOpt = False) -> None:
    """List Notes currently in `.trash/` (recoverable), newest first."""
    from rich.table import Table

    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    paths = sorted(vault.iter_trashed_paths(), key=lambda p: p.stat().st_mtime, reverse=True)
    if as_json:
        emit([_trash_entry_json(p) for p in paths])
        return
    if not paths:
        console.print("[dim].trash/ is empty.[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("file", style="dim", no_wrap=True)
    table.add_column("size", justify="right")
    table.add_column("trashed at", style="dim")
    import datetime

    for p in paths:
        st = p.stat()
        table.add_row(
            escape(p.name),
            f"{st.st_size}B",
            datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
        )
    console.print(table)


def _trash_entry_json(path: Path) -> dict[str, Any]:
    import datetime

    st = path.stat()
    try:
        note: Note | None = Note.from_file(path)
    except (OSError, ValueError):
        note = None
    valid = note is not None and note.frontmatter_status == "valid"
    return {
        "name": path.name,
        "id": note.id if valid and note is not None else path.stem,
        "title": note.title if note is not None else "",
        "trashed_from": note.trashed_from if note is not None else None,
        "size": st.st_size,
        "trashed_at": datetime.datetime.fromtimestamp(st.st_mtime, datetime.UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
    }


@app.command("purge")
def notes_purge(
    name: Annotated[
        str,
        typer.Argument(help="Trashed file name (full basename, e.g. '01HX....md')."),
    ],
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip the confirmation prompt."),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Permanently delete one entry from `.trash/` (irreversible)."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    target = vault.trash_dir / name
    if not target.exists():
        fail("not_found", f"not in .trash/: {name}")
    if not yes and not as_json:
        console.print(f"[bold red]permanent delete:[/bold red] {escape(str(target))}")
    if not confirm_or_fail("really purge?", yes=yes):
        console.print("[dim]cancelled[/dim]")
        return
    # Read the id before the file goes so the Drive copy is deleted for
    # good, not just trashed (what DELETE /api/trash/{name} does).
    try:
        purged = Note.from_file(target)
    except (OSError, ValueError):
        purged = None
    try:
        vault.purge_trashed(name)
    except (ValueError, FileNotFoundError) as exc:
        fail("invalid_input", str(exc))
    if purged is not None:
        mark_purged(vault.root, [purged.id])
    if as_json:
        emit({"purged": name})
    else:
        console.print(f"[red]purged[/red] {escape(name)}")


@app.command("mkdir")
def notes_mkdir(
    folder: Annotated[
        str,
        typer.Argument(help="Forward-slash path under notes/, e.g. 'projects/knowlet'."),
    ],
    as_json: JsonOpt = False,
) -> None:
    """Create a folder under `notes/` (idempotent)."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    try:
        target = vault.mkdir_folder(folder)
    except ValueError as exc:
        fail("invalid_input", str(exc))
    if as_json:
        emit({"path": _rel(vault, target)})
    else:
        console.print(f"[green]created[/green] → {escape(str(target))}")


def _rel(vault: Vault, path: Path) -> str:
    try:
        return "/".join(path.resolve().relative_to(vault.notes_dir.resolve()).parts)
    except ValueError:
        return str(path)


@app.command("mv")
def notes_mv(
    note_id: Annotated[str, typer.Argument(help="Note id (or 8-char prefix).")],
    target_folder: Annotated[
        str,
        typer.Argument(help="Target folder under notes/ (empty / '.' = root)."),
    ] = "",
    as_json: JsonOpt = False,
) -> None:
    """Move a single Note to a target folder. Filename (ULID) preserved."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        meta = _resolve_note_meta(idx, note_id)
        with note_errors():
            path = locate_note_file(vault, idx, meta["id"])
        clean_folder = "" if target_folder in (".", "/") else target_folder
        with vault.batched_events():
            try:
                new_path = vault.move_note(path, clean_folder, note_id=meta["id"])
            except FileNotFoundError as exc:
                fail("not_found", f"note file missing on disk: {exc}")
            except (ValueError, FileExistsError) as exc:
                fail("invalid_input", str(exc))
            _persist_folder_hint(vault, new_path)
            idx.update_note_path(meta["id"], str(new_path))
        mark_dirty(vault.root, [meta["id"]])
        if as_json:
            emit({"id": meta["id"], "folder": vault.folder_of(new_path), "path": str(new_path)})
        else:
            console.print(f"[green]moved[/green] → {escape(str(new_path))}")
    finally:
        idx.close()


@app.command("mvfolder")
def notes_mvfolder(
    src: Annotated[str, typer.Argument(help="Source folder under notes/.")],
    dst_parent: Annotated[
        str,
        typer.Argument(help="Destination parent folder ('.' = root)."),
    ] = "",
    as_json: JsonOpt = False,
) -> None:
    """Move a folder under a different parent. Index paths re-sync."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        clean_parent = "" if dst_parent in (".", "/") else dst_parent
        with vault.batched_events():
            try:
                new_path = vault.move_folder(src, clean_parent)
            except FileNotFoundError as exc:
                fail("not_found", str(exc))
            except (ValueError, FileExistsError) as exc:
                fail("invalid_input", str(exc))
            moved = _resync_moved_folder(vault, idx, vault.notes_dir / src, new_path)
        mark_dirty(vault.root, moved)
        if as_json:
            emit({"path": _rel(vault, new_path), "moved_note_ids": moved})
        else:
            console.print(f"[green]moved[/green] → {escape(str(new_path))}")
    finally:
        idx.close()


@app.command("rnfolder")
def notes_rnfolder(
    folder: Annotated[str, typer.Argument(help="Existing folder path under notes/.")],
    new_name: Annotated[str, typer.Argument(help="New basename (no slashes).")],
    as_json: JsonOpt = False,
) -> None:
    """Rename a folder in place. Index paths re-sync."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        with vault.batched_events():
            try:
                new_path = vault.rename_folder(folder, new_name)
            except FileNotFoundError as exc:
                fail("not_found", str(exc))
            except (ValueError, FileExistsError) as exc:
                fail("invalid_input", str(exc))
            moved = _resync_moved_folder(vault, idx, vault.notes_dir / folder, new_path)
        mark_dirty(vault.root, moved)
        if as_json:
            emit({"path": _rel(vault, new_path), "moved_note_ids": moved})
        else:
            console.print(f"[green]renamed[/green] → {escape(str(new_path))}")
    finally:
        idx.close()


@app.command("backlinks")
def notes_backlinks(
    note_id: Annotated[str, typer.Argument(help="Note id (or 8-char prefix).")],
    as_json: JsonOpt = False,
) -> None:
    """List notes that reference this one via `[[Title]]`.

    Phase 1 C slice 1 — CLI peer of `GET /api/notes/{id}/backlinks` per
    [ADR-0008](docs/decisions/0008-cli-parity-discipline.md). Output:
    grouped by source title, with line + sentence preview."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        meta = _resolve_note_meta(idx, note_id)

        title = (meta.get("title") or "").strip()
        if not title:
            if as_json:
                emit([])
                return
            console.print("[dim](note has no title; cannot resolve backlinks)[/dim]")
            return

        results = find_backlinks(
            title,
            vault.iter_note_paths(),
            exclude_id=meta["id"],
        )
        if as_json:
            emit(
                [
                    {
                        "source_id": b.source_id,
                        "source_title": b.source_title,
                        "line": b.line,
                        "sentence": b.sentence,
                    }
                    for b in results
                ]
            )
            return
        if not results:
            console.print(
                f"[dim]no other note links to {escape(repr(title))} via [[Title]] yet.[/dim]"
            )
            return

        # Group by source for the same shape as the right rail.
        current_source: str | None = None
        for b in results:
            if b.source_title != current_source:
                console.print(f"\n[bold cyan]{escape(b.source_title)}[/bold cyan]")
                current_source = b.source_title
            console.print(
                f"  [dim]L{b.line}[/dim]  {escape(b.sentence)}",
            )
        console.print(
            f"\n[dim]{len(results)} mention(s) across "
            f"{len({b.source_id for b in results})} note(s).[/dim]"
        )
    finally:
        idx.close()


@app.command("rmfolder")
def notes_rmfolder(
    folder: Annotated[str, typer.Argument(help="Folder under notes/ to delete.")],
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation prompt."),
    ] = False,
    as_json: JsonOpt = False,
) -> None:
    """Delete a folder. All notes inside are soft-deleted to `.trash/`."""
    set_json_mode(as_json)
    vault = resolve_vault_or_die()
    cfg = load_config_or_default(vault)
    idx = make_index(vault, cfg)
    try:
        if not yes and not as_json:
            console.print(
                f"[bold yellow]about to trash every note under:[/bold yellow] {escape(folder)}"
            )
        if not confirm_or_fail("continue?", yes=yes):
            console.print("[dim]cancelled[/dim]")
            return
        with vault.batched_events():
            try:
                trashed = vault.delete_folder(folder)
            except FileNotFoundError as exc:
                fail("not_found", str(exc))
            except ValueError as exc:
                fail("invalid_input", str(exc))
            # delete_folder validated `folder`; the index rows still carry
            # the pre-trash paths.
            stale_ids = set(_index_ids_by_path_under(vault, idx, vault.notes_dir / folder).values())
            for trashed_path in trashed:
                try:
                    trashed_note = Note.from_file(trashed_path)
                except (OSError, ValueError):
                    continue
                if trashed_note.frontmatter_status == "valid" and not trashed_note.id_assigned:
                    stale_ids.add(trashed_note.id)
            for stale_id in sorted(stale_ids):
                idx.delete_note(stale_id)
        mark_deleted(vault.root, sorted(stale_ids))
        if as_json:
            emit({"path": folder.strip().strip("/"), "trashed_note_ids": sorted(stale_ids)})
        else:
            console.print(f"[yellow]trashed {len(trashed)} note(s) → .trash/[/yellow]")
    finally:
        idx.close()
