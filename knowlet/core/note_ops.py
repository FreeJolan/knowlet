"""Note-level operations shared by every interface.

The web UI, the CLI and (through the CLI) external agents create, edit,
read and search notes through these functions, so the rules — inline
``#tag`` merging, optimistic-concurrency checks, index upkeep, agent
provenance — live in one place (ADR-0008, ADR-0030).

Who is acting comes from ``vault.agent``: ``None`` is the user; a name
(``"claude-code"``) is an external agent. Agent edits are stamped in the
note's frontmatter; a later content edit by the user clears the stamp,
because the user has now been the last one through the text (ADR-0030
§3, amending ADR-0029 principle 1).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from knowlet.config import KnowletConfig
from knowlet.core.index import Index
from knowlet.core.inline_tags import merge_with_inline_tags
from knowlet.core.note import DEFAULT_NOTE_KIND, Note, NoteKind, new_id
from knowlet.core.vault import Vault

ORIGIN_KEY = "_origin"
ORIGIN_AGENT_KEY = "_origin_agent"
OriginKind = Literal["ai-drafted", "ai-revised"]
_ORIGIN_KINDS: tuple[str, ...] = ("ai-drafted", "ai-revised")


# ------------------------------------------------------------------ errors


class NoteOpError(Exception):
    """Base for failures callers map to a user-facing error."""


class NoteNotFoundError(NoteOpError, LookupError):
    pass


class AmbiguousNoteIdError(NoteOpError):
    def __init__(self, needle: str, candidates: list[dict[str, str]]):
        self.needle = needle
        self.candidates = candidates
        super().__init__(f"id prefix {needle!r} matches {len(candidates)} notes; pass a longer id")


class NoteGoneError(NoteOpError):
    """The index knows the note but its file is missing on disk."""


class NoteConflictError(NoteOpError):
    """The note changed since the caller read it."""


class InvalidNoteInputError(NoteOpError, ValueError):
    pass


class TemplateNotFoundError(NoteOpError, LookupError):
    pass


class CorruptedNoteError(NoteOpError):
    """The note's frontmatter can't be parsed; rewriting it would replace
    its title, tags and other properties with defaults."""


# ------------------------------------------------------------------ provenance


@dataclass(frozen=True)
class NoteOrigin:
    kind: OriginKind
    agent: str | None

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "agent": self.agent}


def note_origin(note: Note) -> NoteOrigin | None:
    kind = note.extra_meta.get(ORIGIN_KEY)
    if kind not in _ORIGIN_KINDS:
        return None
    agent = note.extra_meta.get(ORIGIN_AGENT_KEY)
    return NoteOrigin(kind=kind, agent=str(agent) if agent else None)


def stamp_agent_origin(note: Note, agent: str, *, created: bool) -> None:
    """Mark ``note`` as written by ``agent``. A note the agent created and
    the user has not edited since stays ``ai-drafted``."""
    drafted = created or note.extra_meta.get(ORIGIN_KEY) == "ai-drafted"
    note.extra_meta[ORIGIN_KEY] = "ai-drafted" if drafted else "ai-revised"
    note.extra_meta[ORIGIN_AGENT_KEY] = agent


def clear_agent_origin(note: Note) -> None:
    note.extra_meta.pop(ORIGIN_KEY, None)
    note.extra_meta.pop(ORIGIN_AGENT_KEY, None)


# ------------------------------------------------------------------ lookup


def resolve_note_meta(index: Index, needle: str) -> dict[str, Any]:
    """Index row for a full note id or a unique id prefix."""
    needle = needle.strip()
    if not needle:
        raise InvalidNoteInputError("note id is empty")
    meta = index.get_note_meta(needle)
    if meta is not None:
        return meta
    matches = [row for row in index.list_notes(limit=None) if row["id"].startswith(needle)]
    if not matches:
        raise NoteNotFoundError(f"note not found: {needle}")
    if len(matches) > 1:
        raise AmbiguousNoteIdError(
            needle,
            [
                {"id": row["id"], "title": row.get("title") or ""}
                for row in sorted(matches, key=lambda r: r["id"])
            ],
        )
    resolved = index.get_note_meta(matches[0]["id"])
    if resolved is None:
        raise NoteNotFoundError(f"note not found: {needle}")
    return resolved


def locate_note_file(vault: Vault, index: Index, note_id: str) -> Path:
    """The file of the note the index knows as ``note_id``, inside this vault.

    When the indexed path is stale — the file was moved in Finder, or the
    vault was copied / moved so the index holds absolute paths of the old
    location — the note is found by id inside this vault and the index row
    repaired, so callers need not know to reindex. A path outside the
    vault is never followed."""
    meta = index.get_note_meta(note_id)
    if meta is None:
        raise NoteNotFoundError(f"note not found: {note_id}")
    path: Path | None
    try:
        path = vault.resolve_note_path_from_index(meta["path"])
    except ValueError:
        path = None
    if path is None or not path.is_file():
        path = vault.find_note_path_by_id(note_id)
        if path is None:
            raise NoteGoneError(f"note file missing on disk: {meta.get('path')}")
        index.update_note_path(note_id, str(path))
    return path


def load_note(vault: Vault, index: Index, note_id: str) -> Note:
    """Read the note the index knows as ``note_id``.

    The returned note carries ``note_id`` even when its frontmatter is
    unreadable (a corrupted note gets a fresh synthesized id on every
    parse; the index id is the stable handle)."""
    path = locate_note_file(vault, index, note_id)
    try:
        note = vault.read_note(path)
    except FileNotFoundError as exc:
        raise NoteGoneError(f"note file missing on disk: {path}") from exc
    note.id = note_id
    return note


def indexed_folder(vault: Vault, stored_path: str | None) -> str:
    """Folder of an index ``path`` value. Rows may store the path relative
    to ``notes/`` ("sub/<id>.md"), which ``folder_of`` alone reads as root."""
    if not stored_path:
        return ""
    try:
        return vault.folder_of(vault.resolve_note_path_from_index(stored_path))
    except (TypeError, ValueError):
        return ""


def _is_template_folder(folder: str) -> bool:
    return folder.split("/", 1)[0] == Vault.TEMPLATE_DIR


# ------------------------------------------------------------------ write


def _upsert(index: Index, config: KnowletConfig, note: Note) -> None:
    index.upsert_note(
        note,
        chunk_size=config.retrieval.chunk_size,
        chunk_overlap=config.retrieval.chunk_overlap,
    )


def create_note(
    vault: Vault,
    index: Index,
    config: KnowletConfig,
    *,
    title: str,
    body: str = "",
    tags: Iterable[str] = (),
    folder: str | None = None,
    kind: NoteKind | None = None,
    template_id: str | None = None,
    source: str | None = None,
) -> Note:
    """Create, write and index a new note. ``template_id`` pre-fills the
    body (and kind) from a template under ``notes/_templates/``."""
    clean_title = title.strip()
    if not clean_title:
        raise InvalidNoteInputError("title is empty")
    note_kind: NoteKind = kind or DEFAULT_NOTE_KIND
    if template_id:
        if body:
            raise InvalidNoteInputError("pass either a template or a body, not both")
        body, template_kind = _template_body(vault, template_id, clean_title)
        note_kind = kind or template_kind
    note = Note(
        id=new_id(),
        title=clean_title,
        body=body,
        tags=merge_with_inline_tags(list(tags), body),
        kind=note_kind,
        source=source or None,
    )
    if vault.agent:
        stamp_agent_origin(note, vault.agent, created=True)
    with vault.batched_events():
        try:
            vault.write_note(note, folder=folder or None)
        except ValueError as exc:
            raise InvalidNoteInputError(str(exc)) from exc
        _upsert(index, config, note)
    return note


def _template_body(vault: Vault, template_id: str, title: str) -> tuple[str, NoteKind]:
    for p in vault.iter_templates():
        try:
            tpl = vault.read_note(p)
        except FileNotFoundError:
            continue
        if tpl.id == template_id:
            return vault.apply_template_placeholders(tpl.body, title=title), tpl.kind
    raise TemplateNotFoundError(f"template not found: {template_id}")


def appended_body(body: str, addition: str) -> str:
    """``addition`` as a new paragraph after ``body``."""
    addition = addition.strip("\n")
    if not body.strip():
        return addition + "\n"
    return body.rstrip("\n") + "\n\n" + addition + "\n"


def update_note(
    vault: Vault,
    index: Index,
    config: KnowletConfig,
    note_id: str,
    *,
    title: str | None = None,
    body: str | None = None,
    append: str | None = None,
    tags: Sequence[str] | None = None,
    add_tags: Iterable[str] = (),
    remove_tags: Iterable[str] = (),
    aliases: Sequence[str] | None = None,
    base_updated_at: str | None = None,
    refuse_corrupted: bool = False,
) -> Note:
    """Edit a note in place, re-index it and return it.

    ``tags`` replaces the tag list; ``add_tags`` / ``remove_tags`` adjust
    it. Inline ``#tags`` newly typed into the body are merged in.
    ``aliases``: ``None`` leaves them alone, a list replaces them.
    ``base_updated_at``: when given and the note has changed since, the
    edit is refused with :class:`NoteConflictError` and nothing is written.
    ``refuse_corrupted`` (always on for agents): a note whose frontmatter
    can't be parsed is refused with :class:`CorruptedNoteError` instead of
    being rewritten with default properties. The app shows a repair notice
    before the user edits such a note; callers without one must refuse.
    """
    if body is not None and append is not None:
        raise InvalidNoteInputError("pass either a new body or text to append, not both")
    note = load_note(vault, index, note_id)
    if note.frontmatter_status == "corrupted" and (refuse_corrupted or vault.agent):
        raise CorruptedNoteError(
            f"note {note_id} has unreadable properties (frontmatter): "
            f"{note.frontmatter_corruption or 'parse error'}"
        )
    if base_updated_at is not None and base_updated_at != note.updated_at:
        raise NoteConflictError(
            "note changed on disk since it was loaded "
            f"(base {base_updated_at}, now {note.updated_at}); reload before saving"
        )

    previous_title, previous_body = note.title, note.body
    if title is not None:
        note.title = title.strip() or note.title
    if body is not None:
        note.body = body
    elif append is not None:
        note.body = appended_body(note.body, append)
    content_changed = note.title != previous_title or note.body != previous_body

    removed = set(remove_tags)
    next_tags = [t for t in (list(tags) if tags is not None else note.tags) if t not in removed]
    for tag in add_tags:
        if tag not in next_tags:
            next_tags.append(tag)
    note.tags = merge_with_inline_tags(next_tags, note.body, previous_body=previous_body)
    if aliases is not None:
        note.aliases = [a.strip() for a in aliases if a and a.strip()]

    if content_changed:
        if vault.agent:
            stamp_agent_origin(note, vault.agent, created=False)
        else:
            clear_agent_origin(note)
    with vault.batched_events():
        vault.write_note(note)
        _upsert(index, config, note)
    return note


# ------------------------------------------------------------------ read


@dataclass(frozen=True)
class NoteHit:
    id: str
    title: str
    folder: str
    snippet: str
    score: float


def search_notes(
    vault: Vault, index: Index, query: str, *, top_k: int, rrf_k: int = 60
) -> list[NoteHit]:
    """Hybrid (keyword + vector) search. Templates are storage for the
    templates dialog, not knowledge, so they are left out."""
    q = query.strip()
    if not q:
        return []
    out: list[NoteHit] = []
    for h in index.search(query=q[:4000], top_k=top_k, rrf_k=rrf_k):
        folder = indexed_folder(vault, h.path)
        if _is_template_folder(folder):
            continue
        out.append(
            NoteHit(
                id=h.note_id,
                title=(h.title or "(untitled)").strip(),
                folder=folder,
                snippet=(h.snippet or "").strip(),
                score=float(h.score),
            )
        )
    return out


def list_note_rows(
    vault: Vault,
    index: Index,
    *,
    folder: str | None = None,
    limit: int | None = None,
    order: str = "updated_at",
) -> list[dict[str, Any]]:
    """Index rows (newest first) with their folder; ``folder`` keeps only
    notes directly inside it (``""`` = top level)."""
    rows = index.list_notes(limit=None if folder is not None else limit, order=order)
    out: list[dict[str, Any]] = []
    for row in rows:
        row_folder = indexed_folder(vault, row.get("path"))
        if folder is not None and row_folder != folder:
            continue
        out.append({**row, "folder": row_folder})
        if limit is not None and len(out) >= limit:
            break
    return out


@dataclass(frozen=True)
class FolderSummary:
    path: str
    note_count: int


def list_folders(vault: Vault, index: Index) -> list[FolderSummary]:
    """Every user folder under ``notes/`` with the number of notes
    directly inside it. The templates store is not a user folder."""
    counts: dict[str, int] = {}
    for row in index.list_notes(limit=None):
        f = indexed_folder(vault, row.get("path"))
        counts[f] = counts.get(f, 0) + 1
    out: list[FolderSummary] = []
    for p in vault.iter_folders():
        rel = "/".join(p.relative_to(vault.notes_dir).parts)
        if _is_template_folder(rel):
            continue
        out.append(FolderSummary(path=rel, note_count=counts.get(rel, 0)))
    return sorted(out, key=lambda f: f.path.lower())


def folder_exists(vault: Vault, folder: str) -> bool:
    if not folder:
        return True
    try:
        return vault._resolve_subpath(folder).is_dir()
    except ValueError:
        return False
