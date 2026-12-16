"""Vault: filesystem layout, Note read/write, vault initialization."""

from __future__ import annotations

import os
import secrets
import shutil
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from knowlet.config import VAULT_MARKER_DIR
from knowlet.core.audit_log import AuditEvent, AuditEventStore
from knowlet.core.backups import BackupStore
from knowlet.core.note import (
    Note,
    frontmatter_with_assigned_id,
    frontmatter_with_replaced_id,
    new_id,
    now_iso,
)
from knowlet.core.vault_identity import ensure_vault_id

NOTES_DIR = "notes"
USERS_DIR = "users"
PROFILE_FILENAME = "me.md"
CARDS_DIR = "cards"
TASKS_DIR = "tasks"
DRAFTS_DIR = "drafts"
DIGEST_DIR = "digest"
DIGEST_SOURCES_DIR = "sources"
DIGEST_ITEMS_DIR = "items"
INDEX_DB = "index.sqlite"
CONVERSATIONS_DIR = "conversations"
BACKUPS_DIR = "backups"


# Phase 3 Stage 2 Step 2.6 — starter wiki_schema.md.
#
# Written into a freshly-init'd vault to demonstrate (a) what the file
# is for, (b) the Rule + **Why:** pattern (per ADR-0024 §3.4 borrowed
# from mature agents' rules-file convention), and (c) how it ties into
# the multi-level merge with ``~/.knowlet/wiki_schema.md``.
#
# The starter is written exactly once on vault init; if the user
# already has a wiki_schema.md it is NOT overwritten. Subsequent
# edits are theirs.
_WIKI_SCHEMA_STARTER = """\
# Wiki Schema — Vault Writing Conventions

> This file is read by knowlet AI roles (chat / capture / linter / …)
> on every call. It's how you teach the AI **how this vault is written**:
> naming, voice, structure, the rules YOU care about.
>
> Two-level merge (per ADR-0024 §3.4):
>   1. `~/.knowlet/wiki_schema.md` — your cross-vault defaults
>   2. `<this-vault>/.knowlet/wiki_schema.md` — vault-specific overrides
>
> Empty / non-existent files are silently skipped. Delete this starter
> if you want a fully empty schema.

## Style: write rules as `Rule + Why:`

Every convention below pairs a one-line rule with a `**Why:**` line.
The Why isn't decoration — it lets the AI judge edge cases instead
of mechanically following the rule (per ADR-0024 §3.4 "Rule + Why
mode", borrowed from mature agents' rules-file convention).

## Examples

- **Default to kebab-case filenames** (e.g. `rag-vs-fine-tuning.md`).
  **Why:** Easier to type, more URL-friendly, plays well with Finder
  search.

- **Use first-person singular for personal-experience notes**.
  **Why:** This vault is mine; rewriting in passive voice signals
  the note is impersonal reference (which it isn't).

- **Headings: `##` for top-level sections inside a note** (skip `#`,
  the title is in frontmatter).
  **Why:** Lets the file render correctly in both Obsidian and the
  knowlet web UI without a duplicate H1.

## Customize this file

Add / remove rules to taste. The AI reads whatever's here on the
next prompt — no restart needed.
"""


def atomic_write_text(target: Path, text: str) -> None:
    """Write ``text`` to ``target`` via a temp file that is unique to
    this writer, fsync'd before the atomic rename.

    A shared fixed ``<name>.tmp`` lets two concurrent writers of the
    same note publish each other's half-written bytes; a missing fsync
    lets a power loss publish an empty / truncated file. The temp file
    is created with ``O_EXCL`` and mode ``0o666`` (filtered by the
    process umask) so the published file keeps the same permissions a
    plain ``write_text`` would give it — unlike ``mkstemp``'s 0600.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    while True:
        tmp = target.with_name(f"{target.name}.{secrets.token_hex(6)}.tmp")
        try:
            fd = os.open(tmp, flags, 0o666)
        except FileExistsError:
            continue
        break
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(target)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise


def _same_file(a: Path, b: Path) -> bool:
    """True when both paths name one existing file / folder — e.g. two
    spellings differing only in case on a case-insensitive filesystem."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _ensure_wiki_schema_template(path: Path) -> None:
    """Write the starter ``wiki_schema.md`` if and only if the file
    doesn't exist yet. Idempotent: never overwrites user edits."""
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_WIKI_SCHEMA_STARTER, encoding="utf-8")


class Vault:
    """Filesystem operations on a knowlet vault."""

    def __init__(
        self,
        root: Path,
        *,
        audit_log: AuditEventStore | None = None,
        backups: BackupStore | None = None,
        agent: str | None = None,
    ):
        self.root = root.resolve()
        # Optional audit log. When set, Note write/trash/restore emit
        # events through it (per ADR-0023 §3 + ADR-0018). Pass None
        # in tests / scripts that don't care about the audit trail —
        # the producer methods are no-ops in that case.
        self.audit_log = audit_log
        # Phase 2 E Slice 4.E — per-file overwrite-time backup
        # (ADR-0018 §4). When set, Note overwrites copy the prior
        # bytes into .knowlet/backups/note/<id>.<ts>.md before the
        # rename. None = no backup taken (tests / migration tools).
        self.backups = backups
        # ADR-0030 — the external agent acting through this handle
        # (``"claude-code"``), or None when it is the user. Audit events
        # are attributed to it; note_ops stamps agent provenance.
        self.agent = agent
        # Events held back by ``batched_events`` (None = publish at once).
        self._pending_events: list[AuditEvent] | None = None

    @contextmanager
    def batched_events(self) -> Iterator[None]:
        """Hold audit events until the block ends, then publish them.

        The app refreshes when another process appends an event and reads
        its file tree from the search index (ADR-0030). A write wrapped
        here together with its index update is therefore never seen
        half-done: the event appears only once the index agrees. Events
        are published even if the block raises (what was written stays
        audited). Nesting is fine; the outermost block publishes."""
        if self._pending_events is not None:
            yield
            return
        self._pending_events = []
        try:
            yield
        finally:
            pending, self._pending_events = self._pending_events, None
            for event in pending:
                self._append_event(event)

    def _emit(
        self,
        kind: str,
        entity_id: str,
        payload: dict[str, object],
        *,
        actor: str | None = None,
        entity_type: str = "note",
    ) -> None:
        """Emit an audit event (Note-scoped unless ``entity_type`` says
        otherwise). ``actor`` defaults to the user, or to ``llm`` with the
        agent's name in the payload when an agent holds this handle.
        No-op when audit_log is None. Failures are swallowed — the audit
        trail must never break the user's actual write path."""
        if self.audit_log is None:
            return
        if actor is None:
            actor = "llm" if self.agent else "user"
            if self.agent:
                payload = {**payload, "agent": self.agent}
        event = AuditEvent(
            kind=kind,
            entity_type=entity_type,
            entity_id=entity_id,
            actor=actor,  # type: ignore[arg-type]
            payload=payload,
        )
        if self._pending_events is not None:
            self._pending_events.append(event)
            return
        self._append_event(event)

    def _append_event(self, event: AuditEvent) -> None:
        if self.audit_log is None:
            return
        kind, entity_id = event.kind, event.entity_id
        try:
            self.audit_log.append(event)
        except Exception:
            # Audit failure is logged but never raises into the write
            # path. (We deliberately don't import logging at module
            # top — the Vault is otherwise dep-light.)
            import logging

            logging.getLogger(__name__).warning(
                "audit log append failed for %s/%s",
                kind,
                entity_id,
                exc_info=True,
            )

    def drafts_revision(self) -> int:
        """Changes whenever a draft is added, edited or removed: drafts are
        rewritten atomically inside one flat directory, so its mtime moves.
        Part of the app's "changed behind my back?" token (ADR-0030)."""
        try:
            return self.drafts_dir.stat().st_mtime_ns
        except OSError:
            return 0

    @property
    def notes_dir(self) -> Path:
        return self.root / NOTES_DIR

    @property
    def users_dir(self) -> Path:
        return self.root / USERS_DIR

    @property
    def profile_path(self) -> Path:
        return self.users_dir / PROFILE_FILENAME

    @property
    def cards_dir(self) -> Path:
        return self.root / CARDS_DIR

    @property
    def tasks_dir(self) -> Path:
        return self.root / TASKS_DIR

    @property
    def drafts_dir(self) -> Path:
        return self.root / DRAFTS_DIR

    @property
    def digest_sources_dir(self) -> Path:
        return self.state_dir / DIGEST_DIR / DIGEST_SOURCES_DIR

    @property
    def digest_items_dir(self) -> Path:
        return self.state_dir / DIGEST_DIR / DIGEST_ITEMS_DIR

    @property
    def state_dir(self) -> Path:
        return self.root / VAULT_MARKER_DIR

    @property
    def db_path(self) -> Path:
        return self.state_dir / INDEX_DB

    @property
    def conversations_dir(self) -> Path:
        return self.state_dir / CONVERSATIONS_DIR

    @property
    def backups_dir(self) -> Path:
        return self.state_dir / BACKUPS_DIR

    def init_layout(self) -> None:
        """Create the directory structure. Idempotent."""
        self.notes_dir.mkdir(parents=True, exist_ok=True)
        self.users_dir.mkdir(parents=True, exist_ok=True)
        self.cards_dir.mkdir(parents=True, exist_ok=True)
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        self.drafts_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.digest_sources_dir.mkdir(parents=True, exist_ok=True)
        self.digest_items_dir.mkdir(parents=True, exist_ok=True)
        self.conversations_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        # Phase 3 Stage 2 — write a starter wiki_schema.md if none
        # exists. The template demonstrates the Rule + Why pattern
        # (per ADR-0024 §3.4) and explains what wiki_schema is for.
        ensure_vault_id(self.root)
        _ensure_wiki_schema_template(self.state_dir / "wiki_schema.md")

    def iter_note_paths(self) -> Iterator[Path]:
        """Yield every Note file under `notes/` recursively.

        M7.0.2: previously this was a non-recursive `glob("*.md")` which
        silently skipped any user-organized subdirectory. Now we walk the
        whole tree and skip dotdirs (`.trash/` from M7.0.1, plus any
        future hidden bookkeeping). Subdir layout is **user-controlled**
        — we never write into nested dirs ourselves; users move files
        from Finder, then `knowlet reindex` picks them up.
        """
        if not self.notes_dir.exists():
            return iter(())

        def _ok(p: Path) -> bool:
            if not p.is_file():
                return False
            try:
                rel = p.relative_to(self.notes_dir)
            except ValueError:
                return False
            if any(part.startswith(".") for part in rel.parts):
                return False
            # `_attachments/` holds binaries pasted via M7.0.3 — never a Note.
            return rel.parts[0] != "_attachments"

        return (p for p in self.notes_dir.rglob("*.md") if _ok(p))

    def find_note_path_by_id(self, note_id: str) -> Path | None:
        """Find a live note file by its canonical id inside this vault.

        Used as a repair path when the search index points at an old or
        malformed location. The scan is deliberately bounded to live note
        files under `notes/`; it never follows an index path outside the
        vault and it skips `.trash/`.
        """
        from knowlet.core.backlinks import note_links

        needle = note_id.strip()
        if not needle:
            return None
        # Filenames first: knowlet names files ``<id>.md``, so this
        # usually answers without parsing anything. The parse pass reuses
        # the link cache, so repeated misses (favorites checking a
        # deleted note) don't re-read the vault.
        paths = list(self.iter_note_paths())
        for path in paths:
            if path.stem == needle:
                return path
        for path in paths:
            try:
                note = note_links(path)
            except Exception:
                import logging

                logging.getLogger(__name__).debug(
                    "could not parse note while searching by id: %s",
                    path,
                    exc_info=True,
                )
                continue
            if note.id == needle:
                return path
        return None

    # ---------- templates (Phase 1 B slice 8) ----------
    #
    # `_templates/` is the on-disk storage convention for templates,
    # mirroring `_attachments/` — both are reserved top-level folders
    # under `notes/` that the regular file-tree UI hides and that
    # `_resolve_subpath` rejects (so users can't create / rename a
    # collision via the "+" toolbar). Templates are still ordinary
    # markdown files; a Finder user sees and edits them as such.
    # The leading underscore matches the convention `_attachments/`
    # established in M7.0.3 so power users can spot system folders
    # at a glance.

    TEMPLATE_DIR = "_templates"

    def iter_templates(self) -> list[Path]:
        """List the `.md` files under `notes/_templates/`. Returns paths
        sorted alphabetically by filename for stable picker ordering.
        Returns `[]` if the folder hasn't been created yet — callers
        must NOT special-case absence (no NPEs in the API or UI)."""
        root = self.notes_dir / self.TEMPLATE_DIR
        if not root.exists() or not root.is_dir():
            return []
        return sorted(p for p in root.glob("*.md") if p.is_file())

    @staticmethod
    def apply_template_placeholders(
        body: str,
        *,
        title: str,
        date: str | None = None,
    ) -> str:
        """Substitute `{{title}}` and `{{date}}` in a template body.

        `date` defaults to today in ISO 8601 (YYYY-MM-DD). Unknown
        placeholders are left as-is (so a template author can write
        e.g. `{{cursor}}` and rely on a future version handling it).
        Substitution is whole-token: `{{ title }}` (with spaces) also
        matches, mirroring Obsidian Templater behaviour.
        """
        from datetime import date as _date_cls

        ctx = {"title": title, "date": date or _date_cls.today().isoformat()}
        # Match `{{name}}` with optional surrounding whitespace inside
        # the braces. Anything outside the known set falls through.
        import re

        def _sub(m: re.Match[str]) -> str:
            key = m.group(1).strip().lower()
            return ctx.get(key, m.group(0))

        return re.sub(r"\{\{\s*([a-zA-Z_][\w-]*)\s*\}\}", _sub, body)

    def folder_of(self, note_path: Path) -> str:
        """Return the folder of `note_path` relative to `notes/`, with `/`
        as separator. Empty string means top-level. Used by the index +
        web API to give the sidebar a tree structure (M7.0.2)."""
        try:
            rel = note_path.relative_to(self.notes_dir)
        except ValueError:
            return ""
        if len(rel.parts) <= 1:
            return ""
        return "/".join(rel.parts[:-1])

    def resolve_note_path_from_index(self, stored_path: str | Path) -> Path:
        """Resolve an index `notes.path` value to a file under `notes/`.

        Older rows and sync-fed rows may store a path relative to `notes/`
        (for example `archive/01HX.md`). Preserve that folder structure
        instead of falling back to the basename, otherwise note operations
        target the wrong file after a move or migration.
        """
        raw_text = str(stored_path).strip()
        if not raw_text:
            raise ValueError("empty note path")
        raw = Path(raw_text)
        if raw.is_absolute():
            target = raw.resolve()
            notes_root = self.notes_dir.resolve()
            try:
                target.relative_to(notes_root)
            except ValueError as exc:
                raise ValueError(f"note path escapes notes_dir: {raw_text!r}") from exc
            return target
        if raw.parts and raw.parts[0] == NOTES_DIR:
            raw = Path(*raw.parts[1:])
        return self._resolve_subpath(raw.as_posix())

    def read_note(self, path: Path) -> Note:
        """Load a Note from disk. If the file has no frontmatter at
        all (an external markdown import — task #108 case A), this
        method materializes synthesized defaults to disk on the spot
        so the next read sees a canonical ULID-stamped file. The
        in-memory note is re-loaded from the post-write file so
        parallel callers converge on the same canonical version
        rather than each holding a stale freshly-minted ULID."""
        note = Note.from_file(path)
        if note.frontmatter_status == "valid" and note.id_assigned:
            # Usually an Obsidian note: add just the id so its comments,
            # key order and timestamps survive (startup reindex does this
            # for every such note). Falls through to a full rewrite when
            # the frontmatter can't be spliced safely. ``newline=""``
            # keeps CRLF files CRLF.
            with path.open(encoding="utf-8", newline="") as f:
                raw_text = f.read()
            patched = frontmatter_with_assigned_id(raw_text, note)
            if patched is not None:
                self._backup_before_overwrite(note.id, path)
                atomic_write_text(path, patched)
                self._emit("note.updated", note.id, {"title": note.title}, actor="system")
                return Note.from_file(path)
        if note.frontmatter_status == "auto_filled" or (
            note.frontmatter_status == "valid" and note.id_assigned
        ):
            # Persist the synthesized frontmatter atomically. After
            # the write, the file is canonical and a fresh
            # ``from_file`` call returns a "valid" Note. We re-read
            # so our return value reflects exactly what landed on
            # disk (also handles the rare two-callers-race case:
            # whichever lost the rename still gets the winner's id
            # by reading the freshly-canonical file).
            #
            # Valid frontmatter without ``id`` (Obsidian import) takes
            # the same path: otherwise every read — and every reindex —
            # mints a different ULID for the same file.
            #
            # ``touch=False``: nothing was edited, so updated_at stays
            # the file-derived one instead of jumping to "now".
            self.write_note(note, touch=False)
            return Note.from_file(note.path or path)
        # Corrupted notes are returned as-is. The UI shows a warning
        # chip + auto-repair affordance; we don't auto-mutate the
        # user's content unprompted.
        return note

    def write_note(self, note: Note, *, folder: str | None = None, touch: bool = True) -> Path:
        """Atomically write a Note. Returns the final path.

        Resolution order for the destination folder (under `notes/`):
          1. Explicit `folder` arg (e.g. "projects/knowlet").
          2. `note.path` if already set (in-place rewrite preserves location).
          3. `notes/` root (flat) — the original M0 behavior.

        Filename is always `<id>.md` — moving across folders preserves the
        ULID, so the index stays stable.

        ``touch=False`` keeps ``note.updated_at`` as is, for bookkeeping
        writes that don't change what the user wrote.
        """
        if folder is not None:
            parent = self._resolve_subpath(folder)
            parent.mkdir(parents=True, exist_ok=True)
            target = parent / note.filename
        elif note.path is not None:
            target = note.path
            target.parent.mkdir(parents=True, exist_ok=True)
        else:
            self.notes_dir.mkdir(parents=True, exist_ok=True)
            target = self.notes_dir / note.filename
        # Capture create-vs-update BEFORE we overwrite — the file's
        # existence at this moment is the only signal. After the
        # rename below the answer is always "yes, exists".
        is_create = not target.exists()
        # Backup the current bytes BEFORE the atomic rename overwrites
        # them. New writes (is_create) skip — there's no prior state
        # to preserve.
        if not is_create:
            self._backup_before_overwrite(note.id, target)
        note.path = target
        if touch:
            note.updated_at = now_iso()
        atomic_write_text(target, note.to_markdown())
        # Emit AFTER the atomic rename so a failed write doesn't
        # leave a phantom event. Folder is recorded so log readers
        # can see "where did it land".
        self._emit(
            "note.created" if is_create else "note.updated",
            note.id,
            {
                "title": note.title,
                "folder": self.folder_of(target),
            },
        )
        return target

    def reassign_note_id(self, path: Path) -> Note:
        """Give the note at ``path`` a fresh id, persisted to disk after
        backing up the old bytes. Used when two files claim the same id
        (a Finder "Duplicate" copies the frontmatter). Only the ``id:``
        line changes when it can be located; otherwise the frontmatter
        is rewritten. Raises ValueError for a note whose frontmatter
        can't be read (there is nowhere to store the new id)."""
        note = Note.from_file(path)
        if note.frontmatter_status != "valid":
            raise ValueError(f"note has no readable frontmatter to store an id in: {path}")
        old_id = note.id
        note.id = new_id()
        with path.open(encoding="utf-8", newline="") as f:
            patched = frontmatter_with_replaced_id(f.read(), note.id)
        if patched is None:
            self.write_note(note, touch=False)
        else:
            self._backup_before_overwrite(note.id, path)
            atomic_write_text(path, patched)
        self._emit(
            "note.updated",
            note.id,
            {"title": note.title, "reassigned_from": old_id},
            actor="system",
        )
        return Note.from_file(path)

    def _backup_before_overwrite(self, note_id: str, target: Path) -> None:
        """Copy ``target``'s current bytes into the backup store. Per
        ADR-0018 §4 this is best-effort: BackupStore already swallows its
        own internal exceptions, but we ALSO wrap here so a misbehaving
        store impl (or a custom subclass) can never block the write."""
        if self.backups is None:
            return
        try:
            self.backups.backup_before_overwrite("note", note_id, target)
        except Exception:
            import logging

            logging.getLogger(__name__).warning(
                "backup_before_overwrite raised for note %s",
                note_id,
                exc_info=True,
            )

    # ----------------------------------------------------- folder ops (Phase 1 A)

    def _resolve_subpath(self, rel: str) -> Path:
        """Resolve a forward-slash relative path under `notes_dir`.

        Rejects path traversal (`..`), absolute paths, dotdirs, and the
        reserved `_attachments` top-level. Empty / "/" returns notes_dir.
        Returned path is `.resolve()`d and re-checked to be inside notes_dir.
        """
        rel_clean = (rel or "").strip().strip("/")
        if not rel_clean:
            return self.notes_dir
        parts = rel_clean.split("/")
        for part in parts:
            if not part or part in (".", ".."):
                raise ValueError(f"invalid path segment: {part!r}")
            if part.startswith("."):
                raise ValueError(f"dotfiles/dotdirs are reserved: {part!r}")
            if "\\" in part or "/" in part:
                raise ValueError(f"path segment contains slash: {part!r}")
        if parts[0] == "_attachments":
            raise ValueError("_attachments/ is reserved for image-paste")
        target = self.notes_dir.joinpath(*parts).resolve()
        notes_root = self.notes_dir.resolve()
        try:
            target.relative_to(notes_root)
        except ValueError as exc:
            raise ValueError(f"path escapes notes_dir: {rel!r}") from exc
        return target

    def mkdir_folder(self, folder: str) -> Path:
        """Create a folder under `notes/` (idempotent). Returns its path.

        Rejects user-explicit creation of the templates folder
        (`_templates/`) — that one's a system folder, created
        implicitly when the templates UI writes the first template.
        Letting users mkdir it from the file tree by hand would
        violate the abstraction (see slice 8 v2 dogfood note: the
        on-disk convention is meant to be opaque)."""
        rel_clean = (folder or "").strip().strip("/")
        if rel_clean.split("/", 1)[0] == self.TEMPLATE_DIR:
            raise ValueError(
                f"{self.TEMPLATE_DIR}/ is a system folder; create templates via the Templates dialog",
            )
        target = self._resolve_subpath(folder)
        if target == self.notes_dir:
            return target
        existed = target.is_dir()
        target.mkdir(parents=True, exist_ok=True)
        if not existed:
            self._emit_folder("folder.created", target)
        return target

    def _emit_folder(self, kind: str, path: Path, **payload: object) -> None:
        rel = "/".join(self._parts_under_notes(path))
        self._emit(kind, rel, dict(payload), entity_type="folder")

    def iter_folders(self) -> Iterator[Path]:
        """Yield every folder under `notes/` (recursive). Skips dotdirs and
        the `_attachments/` reserved tree."""
        if not self.notes_dir.exists():
            return iter(())

        def _ok(p: Path) -> bool:
            if not p.is_dir():
                return False
            rel = p.relative_to(self.notes_dir)
            if any(part.startswith(".") for part in rel.parts):
                return False
            return rel.parts[0] != "_attachments"

        return (p for p in self.notes_dir.rglob("*") if _ok(p))

    def move_note(self, note_path: Path, target_folder: str, *, note_id: str | None = None) -> Path:
        """Move a note file to `notes/<target_folder>/<filename>`.

        Preserves filename (ULID-based) so the index id stays stable; caller
        must call `Index.update_note_path` to keep the path column in sync.
        Idempotent: moving to current folder is a no-op. ``note_id`` names
        the note in the audit event (defaults to the filename stem).
        """
        if not note_path.exists():
            raise FileNotFoundError(str(note_path))
        parent = self._resolve_subpath(target_folder)
        parent.mkdir(parents=True, exist_ok=True)
        new_path = parent / note_path.name
        # ``samefile``: on a case-insensitive filesystem (macOS) a target
        # folder spelled with different case is the current folder.
        if new_path.resolve() == note_path.resolve() or _same_file(new_path, note_path):
            return note_path
        if new_path.exists():
            raise FileExistsError(f"target exists: {new_path}")
        note_path.rename(new_path)
        self._emit(
            "note.moved",
            note_id or note_path.stem,
            {"from": self.folder_of(note_path), "to": self.folder_of(new_path)},
        )
        return new_path

    def rename_folder(self, folder: str, new_name: str) -> Path:
        """Rename a folder in place. `new_name` is the new basename — `/` not
        allowed. The index needs `update_note_path` for every note inside
        afterwards (caller handles)."""
        if "/" in new_name or new_name in ("", ".", "..") or new_name.startswith("."):
            raise ValueError(f"invalid new folder name: {new_name!r}")
        if "\\" in new_name:
            raise ValueError(f"path segment contains slash: {new_name!r}")
        src_path = self._resolve_subpath(folder)
        if src_path == self.notes_dir:
            raise ValueError("cannot rename notes/ root")
        if not src_path.is_dir():
            raise FileNotFoundError(f"folder not found: {folder}")
        new_path = src_path.parent / new_name
        self._check_reserved_folder_move(src_path, new_path)
        if new_path.exists():
            if not _same_file(new_path, src_path):
                raise FileExistsError(f"target exists: {new_path}")
            if new_path.name == src_path.name:
                return src_path
            # A case-only rename (`projects` → `Projects`) on a
            # case-insensitive filesystem: the "existing" target is the
            # folder itself. Go through a temporary name so filesystems
            # that treat it as a no-op still pick up the new case.
            tmp = src_path.with_name(f".{src_path.name}.{secrets.token_hex(4)}.renaming")
            src_path.rename(tmp)
            try:
                tmp.rename(new_path)
            except BaseException:
                tmp.rename(src_path)
                raise
            self._emit_folder("folder.renamed", new_path, previous=folder)
            return new_path
        src_path.rename(new_path)
        self._emit_folder("folder.renamed", new_path, previous=folder)
        return new_path

    def move_folder(self, folder: str, dst_parent: str) -> Path:
        """Move folder under a different parent. The basename is preserved."""
        src_path = self._resolve_subpath(folder)
        if src_path == self.notes_dir:
            raise ValueError("cannot move notes/ root")
        if not src_path.is_dir():
            raise FileNotFoundError(f"folder not found: {folder}")
        parent = self._resolve_subpath(dst_parent)
        new_path = parent / src_path.name
        self._check_reserved_folder_move(src_path, new_path)
        if new_path.resolve() == src_path.resolve() or _same_file(new_path, src_path):
            return src_path
        # Forbid moving into self or descendants — would orphan everything.
        # (``samefile`` also catches a case-variant spelling on macOS.)
        try:
            new_path.resolve().relative_to(src_path.resolve())
        except ValueError:
            if any(_same_file(anc, src_path) for anc in (parent, *parent.parents)):
                raise ValueError(
                    f"cannot move folder into its own descendant: {dst_parent!r}"
                ) from None
        else:
            raise ValueError(f"cannot move folder into its own descendant: {dst_parent!r}")
        parent.mkdir(parents=True, exist_ok=True)
        if new_path.exists():
            raise FileExistsError(f"target exists: {new_path}")
        src_path.rename(new_path)
        self._emit_folder("folder.moved", new_path, previous=folder)
        return new_path

    def _check_reserved_folder_move(self, src_path: Path, new_path: Path) -> None:
        """Same rule as ``mkdir_folder`` / ``_resolve_subpath`` for renames
        and moves: a folder may not become (or move into) the reserved
        top-level ``_attachments/`` — never indexed, so its notes would
        vanish — or ``_templates/``, the templates store; nor may those
        system folders themselves be renamed or moved. Renames inside
        one of them stay allowed."""
        reserved = {"_attachments", self.TEMPLATE_DIR}
        src_parts = self._parts_under_notes(src_path)
        new_parts = self._parts_under_notes(new_path)
        if len(src_parts) == 1 and src_parts[0].casefold() in reserved:
            raise ValueError(f"{src_parts[0]}/ is a system folder")
        if (
            new_parts[0].casefold() in reserved
            and new_parts[0].casefold() != src_parts[0].casefold()
        ):
            raise ValueError(f"{new_parts[0]}/ is reserved for knowlet")

    def _parts_under_notes(self, path: Path) -> tuple[str, ...]:
        # ``_resolve_subpath`` hands back resolved paths (or the bare
        # ``notes_dir`` for the root), so accept either spelling.
        for base in (self.notes_dir, self.notes_dir.resolve()):
            try:
                return path.relative_to(base).parts
            except ValueError:
                continue
        raise ValueError(f"path escapes notes_dir: {path}")

    def delete_folder(self, folder: str) -> list[Path]:
        """Trash every note under `folder`, then remove the tree.

        Non-note files left behind (images, PDFs, ``.canvas`` …) are
        never destroyed: if any remain, the whole leftover subtree is
        moved into ``.trash/`` under a collision-free name. Only a tree
        of empty directories is removed outright.

        Returns the new locations of the trashed notes. Caller is
        responsible for removing each note from the index by id.
        """
        src_path = self._resolve_subpath(folder)
        if src_path == self.notes_dir:
            raise ValueError("cannot delete notes/ root")
        if not src_path.is_dir():
            raise FileNotFoundError(f"folder not found: {folder}")
        trashed: list[Path] = []
        # Materialize the list up front — trash_note mutates the tree
        # while we'd otherwise still be iterating it lazily.
        for note_md in sorted(p for p in src_path.rglob("*.md") if p.is_file()):
            trashed.append(self.trash_note(note_md))
        rel = "/".join(self._parts_under_notes(src_path))
        if any(not p.is_dir() for p in src_path.rglob("*")):
            self.trash_dir.mkdir(parents=True, exist_ok=True)
            src_path.rename(self._unique_trash_target(src_path.name))
        else:
            shutil.rmtree(src_path, ignore_errors=False)
        self._emit("folder.deleted", rel, {"trashed_notes": len(trashed)}, entity_type="folder")
        return trashed

    def backup_note(self, path: Path) -> Path:
        """Copy a Note into backups/ before overwriting/deleting it."""
        if not path.exists():
            return path
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        target = self.backups_dir / f"{now_iso().replace(':', '-')}-{path.name}"
        shutil.copy2(path, target)
        return target

    # ----------------------------------------------------- soft-delete (M7.0.1)

    @property
    def trash_dir(self) -> Path:
        """Recoverable Note bin. `notes/.trash/` keeps deleted Notes intact
        (frontmatter + body) so the user can restore by hand or via the
        `knowlet notes restore` CLI. Hidden from `iter_note_paths` because
        it's a dotfolder."""
        return self.notes_dir / ".trash"

    def trash_note(self, path: Path) -> Path:
        """Move a Note's on-disk file into `notes/.trash/`. Returns the
        new path. Idempotent on the file location (a same-name collision
        gets a timestamp suffix). Caller is responsible for removing the
        Note from the index.

        Before moving, annotate the note's frontmatter with
        `trashed_from: <folder>` so a future restore knows which
        subfolder to recreate. This is the only way restore can
        preserve the note's pre-trash location — we have no sidecar
        metadata, the file IS the source of truth.
        """
        if not path.exists():
            raise FileNotFoundError(str(path))
        # Snapshot the original folder BEFORE moving (folder_of needs
        # the path to be inside notes_dir).
        original_folder = self.folder_of(path)
        try:
            note = Note.from_file(path)
            # A corrupted note must move byte-for-byte: ``from_file``
            # does not raise on it, and re-serializing the parsed
            # remnant would drop the damaged (but hand-recoverable)
            # frontmatter text. It restores to root.
            if note.frontmatter_status != "corrupted":
                note.trashed_from = original_folder
                atomic_write_text(path, note.to_markdown())
        except Exception:  # noqa: S110
            # Unreadable file (I/O, encoding) — still trash it as-is;
            # restore will fall back to root. Not great, but better
            # than blocking the delete.
            pass
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        target = self._unique_trash_target(path.name)
        path.rename(target)
        # Emit. note_id is the file stem (filename = "<id>.md").
        # Title may be missing if frontmatter parse failed above —
        # fall back to the stem.
        try:
            note_for_event = Note.from_file(target)
            event_title = note_for_event.title
            note_id = note_for_event.id
        except Exception:
            event_title = target.stem
            note_id = target.stem
        self._emit(
            "note.deleted",
            note_id,
            {"title": event_title, "from_folder": original_folder},
        )
        return target

    def _unique_trash_target(self, name: str) -> Path:
        """Pick a non-existing path under ``.trash/`` for ``name``.

        The timestamp suffix only has second resolution and POSIX
        ``rename`` silently replaces an existing target, so keep probing
        (``-<ts>``, then ``-<ts>-N``) until the name is actually free.
        """
        target = self.trash_dir / name
        if not target.exists():
            return target
        stem = Path(name).stem
        suffix = Path(name).suffix
        ts = now_iso().replace(":", "-")
        counter = 0
        while True:
            unique = f"{stem}-{ts}{suffix}" if counter == 0 else f"{stem}-{ts}-{counter}{suffix}"
            candidate = self.trash_dir / unique
            if not candidate.exists():
                return candidate
            counter += 1

    def restore_note(self, trashed_path: Path) -> Path:
        """Move a trashed Note back to `notes/`. Returns the final path.

        If the note's frontmatter carries `trashed_from`, restore into
        that subfolder (creating it if missing — covers the "user
        deleted ancestor folder, then restored a leaf" case). Strip
        the field from the frontmatter on the way out so the live
        note has clean metadata again.
        """
        if not trashed_path.exists():
            raise FileNotFoundError(str(trashed_path))
        # Read + decide target folder.
        target_dir = self.notes_dir
        note: Note | None
        try:
            note = Note.from_file(trashed_path)
            # Corrupted notes move byte-for-byte (see trash_note) and
            # restore to root.
            if note.frontmatter_status == "corrupted":
                note = None
            else:
                folder = note.trashed_from or ""
                if folder and self._safe_relative_path(folder):
                    target_dir = self.notes_dir / folder
                note.trashed_from = None
        except Exception:
            note = None
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / trashed_path.name
        if target.exists():
            raise FileExistsError(f"cannot restore: {target} already exists in notes/")
        # If we successfully parsed the note, write the cleaned-up
        # frontmatter; otherwise just move the bytes.
        if note is not None:
            atomic_write_text(target, note.to_markdown())
            trashed_path.unlink()
        else:
            trashed_path.rename(target)
        # Emit. Title is best-effort; we may have failed to parse.
        try:
            restored = note if note is not None else Note.from_file(target)
            self._emit(
                "note.restored",
                restored.id,
                {
                    "title": restored.title,
                    "to_folder": self.folder_of(target),
                },
            )
        except Exception:
            self._emit(
                "note.restored",
                target.stem,
                {"to_folder": self.folder_of(target)},
            )
        return target

    def _safe_relative_path(self, rel: str) -> bool:
        """Validate a folder path string against path traversal rules
        without raising. Used by `restore_note` to fall back to root
        on a corrupt `trashed_from` instead of crashing the restore."""
        for part in rel.split("/"):
            if not part or part in (".", "..") or "\\" in part or part.startswith("."):
                return False
        return True

    def iter_trashed_paths(self) -> Iterator[Path]:
        if not self.trash_dir.exists():
            return iter(())
        return (p for p in self.trash_dir.glob("*.md") if p.is_file())

    def purge_trashed(self, name: str) -> Path:
        """Permanently delete one file from `notes/.trash/`. `name` is the
        basename only (no slashes — there are no subfolders in trash).

        Returns the deleted path (already gone from disk on success).
        Raises FileNotFoundError if the entry doesn't exist.
        """
        if "/" in name or "\\" in name or name in ("", ".", "..") or name.startswith("."):
            raise ValueError(f"invalid trash entry name: {name!r}")
        target = self.trash_dir / name
        if not target.exists():
            raise FileNotFoundError(str(target))
        target.unlink()
        self._emit("note.purged", target.stem, {"file": name})
        return target

    # ----------------------------------------------------- attachments (M7.0.3)

    @property
    def attachments_dir(self) -> Path:
        """`notes/_attachments/`. Image-paste lands here; markdown links use
        a relative path (`_attachments/<id>.png`) so notes stay portable
        across Obsidian / iCloud / plain Finder."""
        return self.notes_dir / "_attachments"

    def write_attachment(self, data: bytes, ext: str) -> Path:
        """Save raw bytes as `_attachments/<ULID>.<ext>` and return the full
        path. Caller decides the ext (we validate the allowlist at the
        HTTP layer, not here, so unit tests don't need a fake mimetype)."""
        from knowlet.core.note import new_id

        self.attachments_dir.mkdir(parents=True, exist_ok=True)
        clean_ext = ext.lstrip(".").lower()
        target = self.attachments_dir / f"{new_id()}.{clean_ext}"
        target.write_bytes(data)
        return target

    def attachment_relpath(self, attachment_path: Path) -> str:
        """Return the path relative to `notes/`, slash-joined. Used to
        compose the markdown link the editor inserts."""
        rel = attachment_path.relative_to(self.notes_dir)
        return "/".join(rel.parts)
