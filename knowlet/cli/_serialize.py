"""JSON shapes the CLI prints in ``--json`` mode, and the mapping from
core note errors to CLI errors. Field names follow the web API where one
exists; ids are always complete."""

from __future__ import annotations

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.markup import escape

from knowlet.cli._output import EXIT_UNUSABLE, fail
from knowlet.core.note_ops import (
    AmbiguousNoteIdError,
    CorruptedNoteError,
    InvalidNoteInputError,
    NoteConflictError,
    NoteGoneError,
    NoteHit,
    NoteNotFoundError,
    TemplateNotFoundError,
    note_origin,
)

if TYPE_CHECKING:
    from knowlet.core.card import Card
    from knowlet.core.drafts import Draft
    from knowlet.core.note import Note
    from knowlet.core.vault import Vault


def note_json(vault: Vault, note: Note) -> dict[str, Any]:
    origin = note_origin(note)
    path = note.path
    return {
        "id": note.id,
        "title": note.title,
        "folder": vault.folder_of(path) if path is not None else "",
        "path": str(path) if path is not None else None,
        "tags": list(note.tags),
        "aliases": list(note.aliases),
        "kind": note.kind,
        "status": note.status,
        "source": note.source,
        "created_at": note.created_at,
        "updated_at": note.updated_at,
        "origin": origin.to_dict() if origin else None,
        "frontmatter_status": note.frontmatter_status,
        "body": note.body,
    }


def note_row_json(row: dict[str, Any]) -> dict[str, Any]:
    """Summary of an index row (from ``note_ops.list_note_rows``)."""
    return {
        "id": row["id"],
        "title": row.get("title") or "",
        "folder": row.get("folder", ""),
        "tags": list(row.get("tags") or []),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def hit_json(hit: NoteHit) -> dict[str, Any]:
    return {
        "id": hit.id,
        "title": hit.title,
        "folder": hit.folder,
        "snippet": hit.snippet,
        "score": round(hit.score, 6),
    }


def draft_json(draft: Draft, *, body: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": draft.id,
        "title": draft.title,
        "kind": draft.kind,
        "tags": list(draft.tags),
        "source": draft.source,
        "folder": draft.folder,
        "task_id": draft.task_id,
        "created_at": draft.created_at,
        "updated_at": draft.updated_at,
        "age_days": draft.age_days,
        "has_pending_diff": draft.pending_diff_body is not None,
    }
    if body:
        out["body"] = draft.body
        out["pending_diff_body"] = draft.pending_diff_body
    return out


def card_json(card: Card) -> dict[str, Any]:
    from knowlet.core.card import parse_due

    return {
        "id": card.id,
        "type": card.type,
        "front": card.front,
        "back": card.back,
        "tags": list(card.tags),
        "due": parse_due(card).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def read_text_arg(value: str | None, file: str | None, *, what: str) -> str | None:
    """Text given inline (``--body``) or from a file (``--body-file``,
    ``-`` = stdin). At most one of the two."""
    if value is not None and file is not None:
        fail("invalid_input", f"pass --{what} or --{what}-file, not both")
    if file is None:
        return value
    if file == "-":
        return sys.stdin.read()
    try:
        return Path(file).expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        fail("invalid_input", f"cannot read {file}: {exc.strerror or exc}")


@contextmanager
def note_errors() -> Iterator[None]:
    """Turn core note errors into CLI failures (see knowlet.cli._output)."""
    try:
        yield
    except AmbiguousNoteIdError as exc:
        lines = "\n".join(f"  · {c['id']}  {escape(c['title'])}" for c in exc.candidates)
        fail(
            "ambiguous_id",
            str(exc),
            exit_code=EXIT_UNUSABLE,
            candidates=exc.candidates,
            human=f"[red]ambiguous prefix {escape(repr(exc.needle))} matches "
            f"{len(exc.candidates)} notes; pass a longer id:[/red]\n{lines}",
        )
    except NoteGoneError as exc:
        fail("not_found", str(exc), hint="run `knowlet reindex` to resync the index")
    except (NoteNotFoundError, TemplateNotFoundError) as exc:
        fail("not_found", str(exc))
    except NoteConflictError as exc:
        fail(
            "conflict",
            str(exc),
            hint="read the note again (`knowlet notes show <id> --json`) and retry "
            "with its updated_at",
        )
    except CorruptedNoteError as exc:
        fail(
            "corrupted_frontmatter",
            str(exc),
            hint="nothing was changed; open the note in the Knowlet app and repair its "
            "properties first",
        )
    except InvalidNoteInputError as exc:
        fail("invalid_input", str(exc))
