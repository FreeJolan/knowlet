"""Note entity: Markdown body + frontmatter.

A Note is the only entity type in the MVP. It's stored at
`<vault>/notes/<id>.md` with YAML frontmatter and Markdown body. The
filename is the ULID alone — no title-derived slug — so renaming a
note's title is a pure in-place rewrite. With a slug-suffixed filename,
a rename was a `write new + unlink old` pair, which on iCloud /
Syncthing fans out as a delete + create event and races into
`(conflict)` copies on peers that hadn't pulled yet (2026-05-02
critique #5). The title still lives in frontmatter, so Finder / Obsidian
users can read it, and the chat / web UI display it directly.

Two robustness scenarios this module handles (task #108):

- **Auto-fill** — file has no frontmatter at all (a markdown file
  imported from outside knowlet). ``from_file`` synthesizes
  reasonable defaults from filename / first heading / file
  timestamps and tags the note ``frontmatter_status="auto_filled"``.
  ``Vault.read_note`` then atomically writes the note back so the
  next read sees canonical frontmatter — and so the indexer hands
  out a stable ULID instead of a fresh one each call.

- **Corrupted** — file has frontmatter-shaped content but it's
  broken (missing opening ``---``, missing closing ``---``, or YAML
  parse error). We DON'T crash; we return a Note with body=full raw
  text and ``frontmatter_status="corrupted"`` so the UI can render
  a warning + auto-repair affordance. The user still sees their
  content.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, get_args

import frontmatter
import yaml
from ulid import ULID

from knowlet.config import VAULT_MARKER_DIR

# Phase 2 E Slice 4.C — Note frontmatter v2 status (ADR-0023 §7).
# `active`        — default; the note is live and current.
# `stub`          — auto-detectable as undercooked (e.g. body < 100
#                   chars + zero wikilinks); flagged in lint.
# `needs-update`  — linter saw a newer source contradict this page.
#                   ADR-0024 §5 B forbids the linter from rewriting
#                   body — it can only flip the status.
# `deprecated`    — user-marked superseded; stays around for
#                   backlinks but de-prioritized in search.
NoteStatus = Literal["active", "stub", "needs-update", "deprecated"]
NOTE_STATUSES: tuple[str, ...] = get_args(NoteStatus)
DEFAULT_NOTE_STATUS: NoteStatus = "active"

# Phase 3 Stage 2 — ADR-0029 §4.5 知识 / 资料 two-class distinction.
#
# Knowledge = content the user intends to understand / own / use
# (their own writing, distilled ideas, decisions). Goes through
# review queue / engagement gates.
#
# Reference = content the user wants to find again later (clipped
# webpages, API docs, recipes, source material). Lightweight save
# path; no engagement gate.
#
# Per-source defaults (per ADR-0029 §4.5 default-by-source table):
#  - manual ⌘N / template / chat sediment → "knowledge"
#  - URL paste / PDF drop / mining task   → "reference"
# The chat-with-URL-paste path is "two equal-weight buttons, no
# default" — that's Stage 3 capture-extractor UX.
#
# Schema-version-wise: v1 / v2 notes pre-dating this field default
# to "knowledge" on read (they were manually authored during dev).
NoteKind = Literal["knowledge", "reference"]
NOTE_KINDS: tuple[str, ...] = get_args(NoteKind)
DEFAULT_NOTE_KIND: NoteKind = "knowledge"


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return str(ULID())


# Note ids double as filenames (``<id>.md``). Anything outside this
# alphabet — path separators, ``..``, dots, whitespace, drive colons —
# must never be trusted as an id taken from untrusted frontmatter.
_SAFE_NOTE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def is_safe_note_id(value: object) -> bool:
    """True when ``value`` can be used verbatim as a note filename stem.

    Accepts ULIDs and the slug-style ids knowlet itself writes (e.g.
    the built-in template id); rejects anything that could change the
    directory a ``<id>.md`` path resolves into."""
    return isinstance(value, str) and _SAFE_NOTE_ID_RE.fullmatch(value) is not None


_SLUG_BAD = re.compile(r"[^a-z0-9一-鿿]+")


def slugify(title: str, max_len: int = 40) -> str:
    """Slug for the filename. Keeps ASCII letters/digits and CJK; replaces the rest with `-`."""
    norm = unicodedata.normalize("NFKC", title).strip().lower()
    slug = _SLUG_BAD.sub("-", norm).strip("-")
    if not slug:
        slug = "note"
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-") or "note"
    return slug


# Frontmatter keys owned by the Note dataclass itself. Everything else
# found in a valid frontmatter block is kept in ``Note.extra_meta`` and
# re-emitted by ``to_markdown``.
_CANONICAL_FRONTMATTER_KEYS = frozenset(
    {
        "schema_version",
        "id",
        "title",
        "tags",
        "aliases",
        "created_at",
        "updated_at",
        "source",
        "status",
        "kind",
        "trashed_from",
        "folder",
    }
)

# Frontmatter schema version. Bump this whenever a Note field is added,
# removed, or has its serialization changed in a way old code can't read.
#
# v1 (pre-2026-05-10) — no `status` field.
# v2 (2026-05-10, ADR-0023 §7) — adds `status` (NoteStatus enum). v1
#   notes default to `active` on read; on the next write they're
#   re-stamped as v2 (lazy migration per ADR-0018 §1).
#
# Migration policy: code at schema_version = N must be able to read
# notes written by N-1 without manual intervention. Newer-than-known
# raises (we never silently truncate user data).
NOTE_SCHEMA_VERSION = 2


@dataclass
class Note:
    id: str
    title: str
    body: str
    tags: list[str] = field(default_factory=list)
    # Alternate names this note can be referenced by (Phase 1 D / D3
    # Properties UI). Stored in frontmatter as `aliases: [list]`. Future
    # wiki schema (ADR-0023 §2) will let `[[Alias]]` resolve to the
    # canonical note via this field; today they're metadata-only and
    # the resolver still matches on title.
    aliases: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    source: str | None = None
    path: Path | None = None
    schema_version: int = NOTE_SCHEMA_VERSION
    # Phase 2 E Slice 4.C — Note lifecycle status. v1 notes default
    # to "active" on read; the field is always emitted on write so
    # the frontmatter stays self-describing.
    status: NoteStatus = DEFAULT_NOTE_STATUS
    # Phase 3 Stage 2 — ADR-0029 §4.5. "knowledge" = engage / own;
    # "reference" = file for lookup. Persisted in frontmatter so the
    # raw markdown stays self-describing (works for Obsidian / sync /
    # backup). Default "knowledge" matches the manual-create path.
    kind: NoteKind = DEFAULT_NOTE_KIND
    # When the note is in `notes/.trash/`, this captures the folder
    # (relative to `notes/`) it was sitting in before deletion. `None`
    # when the note is live or when the trash entry pre-dates this
    # field (legacy notes restore to root). Keeps the file portable —
    # if the user opens it from Finder, they can still tell where it
    # came from. Stripped from the frontmatter on restore.
    trashed_from: str | None = None
    # #120 — folder hint persisted into frontmatter so cross-device
    # sync can restore folder layout from a flat Drive appData. None
    # means "root". Drainer sets this from ``vault.folder_of(path)``
    # before pushing; bootstrap reads it when materializing pulled
    # notes into the local vault.
    folder: str | None = None
    # Task #108 — frontmatter robustness. Transient field (NOT
    # persisted by ``to_markdown``); set by ``from_file`` to signal
    # to the API + UI which path produced this Note:
    #   - "valid"        — file had well-formed frontmatter; default.
    #   - "auto_filled"  — file had NO frontmatter at all (external
    #                      markdown import). We synthesized defaults
    #                      from filename + first heading + file
    #                      timestamps. Vault.read_note will persist
    #                      the synthesized frontmatter back so this
    #                      becomes "valid" on the next read; the UI
    #                      should never see this state in practice.
    #   - "corrupted"    — file has frontmatter-shaped content but
    #                      it's broken. ``frontmatter_corruption``
    #                      carries a human-readable reason. The UI
    #                      shows a warning chip + auto-repair button.
    frontmatter_status: Literal["valid", "auto_filled", "corrupted"] = "valid"
    frontmatter_corruption: str | None = None
    # Unknown frontmatter keys (Obsidian ``cssclasses`` / ``publish``,
    # user-custom properties, …) from a valid frontmatter block.
    # ``to_markdown`` re-emits them so an edit in knowlet never drops
    # fields other tools rely on; canonical keys win on collision.
    extra_meta: dict[str, Any] = field(default_factory=dict)
    # Transient (NOT persisted). True when the file had valid
    # frontmatter but no ``id`` key, i.e. ``id`` was assigned by this
    # read (ULID-shaped filename when available, else a fresh ULID).
    # ``Vault.read_note`` persists it once so the identity is stable.
    id_assigned: bool = False

    @property
    def slug(self) -> str:
        # Kept for callers / tests / scripts that still want a title-derived
        # slug for a non-filesystem purpose (display, URL hint, etc.). The
        # filename intentionally does *not* use it.
        return slugify(self.title)

    @property
    def filename(self) -> str:
        return f"{self.id}.md"

    @property
    def content_hash(self) -> str:
        h = hashlib.sha256()
        h.update(self.title.encode("utf-8"))
        h.update(b"\x00")
        h.update(self.body.encode("utf-8"))
        return h.hexdigest()

    def to_markdown(self) -> str:
        # Always stamp with the current schema_version on write — that
        # gives lazy migration of v1 files (next edit upgrades them
        # to v2) per ADR-0018 §1. Unknown keys go first so canonical
        # fields win any collision.
        meta: dict[str, object] = {
            k: v for k, v in self.extra_meta.items() if k not in _CANONICAL_FRONTMATTER_KEYS
        }
        meta.update(
            {
                "schema_version": NOTE_SCHEMA_VERSION,
                "id": self.id,
                "title": self.title,
                "tags": list(self.tags),
                "status": self.status,
                "kind": self.kind,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
            }
        )
        if self.aliases:
            meta["aliases"] = list(self.aliases)
        if self.source:
            meta["source"] = self.source
        if self.trashed_from is not None:
            meta["trashed_from"] = self.trashed_from
        # #120 — only emit folder when explicitly set. Avoids
        # cluttering frontmatter on root-level notes.
        if self.folder is not None:
            meta["folder"] = self.folder
        # Not ``Post(body, **meta)``: keyword arguments must be strings,
        # and YAML keys need not be.
        post = frontmatter.Post(self.body)
        post.metadata.update(meta)
        return str(frontmatter.dumps(post))

    @classmethod
    def from_file(cls, path: Path) -> Note:
        return cls.from_text(path.read_text(encoding="utf-8"), path=path)

    @classmethod
    def from_text(cls, raw_text: str, *, path: Path | None = None) -> Note:
        """Parse a knowlet markdown document from in-memory text.

        ``path`` is optional metadata: when provided it seeds the
        ``Note.path`` field, lets ``_id_from_filename`` reuse a
        ULID-shaped filename, and unlocks file-mtime fallbacks for
        timestamp synthesis. Used by the sync conflict-bundle path
        (where ``remote_text`` arrives as bytes, no path) — see
        Slice S5.5.
        """
        # Windows editors save UTF-8 with a BOM; left in place it hides
        # the opening ``---`` and the whole note reads as frontmatter-less.
        # Dropped here, it is never written back either.
        raw_text = raw_text.removeprefix(_BOM)
        fm_status, meta, body, corruption = _classify_frontmatter(raw_text)

        if fm_status != "valid":
            # Auto-fill / corrupted path. Synthesize the canonical
            # fields from whatever signals we have: filename (ULID
            # if it looks like one), first heading, file mtime/ctime.
            if path is None:
                synthesized_id = new_id()
            elif fm_status == "corrupted":
                # Never persisted (no auto-repair), so it must come out
                # the same on every read or each reindex re-adds the note.
                synthesized_id = _stable_id_from_path(path)
            else:
                synthesized_id = _id_from_filename(path)
            return cls(
                id=synthesized_id,
                title=_first_heading(body) or (path.stem if path else "Untitled"),
                body=body,
                tags=[],
                aliases=[],
                created_at=_iso_from_path_ctime(path) if path else now_iso(),
                updated_at=_iso_from_path_mtime(path) if path else now_iso(),
                source=None,
                path=path,
                schema_version=NOTE_SCHEMA_VERSION,
                status=DEFAULT_NOTE_STATUS,
                kind=DEFAULT_NOTE_KIND,
                trashed_from=None,
                frontmatter_status=fm_status,
                frontmatter_corruption=corruption,
            )

        # Valid frontmatter path — original logic.
        # Pre-versioned notes default to v1 — same shape, just unmarked.
        try:
            schema_version = int(meta.get("schema_version") or 1)
        except (TypeError, ValueError):
            schema_version = 1
        # Status: present on v2+; default "active" on v1 / missing /
        # invalid value (forward-compat per ADR-0018 §1). We don't
        # silently coerce a typo into a valid enum — invalid values
        # log + degrade to default; the next write re-stamps a clean
        # value.
        status_raw = meta.get("status")
        if status_raw in NOTE_STATUSES:
            status: NoteStatus = status_raw
        else:
            if status_raw is not None and schema_version >= 2:
                # Schema claims v2 but status is bogus — surface for
                # the doctor command without raising.
                import logging

                logging.getLogger(__name__).warning(
                    "note %s has invalid status %r; defaulting to %s",
                    path.name if path else "<in-memory>",
                    status_raw,
                    DEFAULT_NOTE_STATUS,
                )
            status = DEFAULT_NOTE_STATUS
        # Phase 3 Stage 2 — kind, same forward-compat shape as status.
        # Missing on legacy notes (or future-schema bogus values) →
        # default "knowledge" (matches manual-create path).
        kind_raw = meta.get("kind")
        if kind_raw in NOTE_KINDS:
            kind: NoteKind = kind_raw
        else:
            if kind_raw is not None:
                import logging

                logging.getLogger(__name__).warning(
                    "note %s has invalid kind %r; defaulting to %s",
                    path.name if path else "<in-memory>",
                    kind_raw,
                    DEFAULT_NOTE_KIND,
                )
            kind = DEFAULT_NOTE_KIND
        trashed_from_raw = meta.get("trashed_from")
        trashed_from = str(trashed_from_raw) if trashed_from_raw is not None else None
        folder_raw = meta.get("folder")
        folder = str(folder_raw) if folder_raw is not None else None
        fallback_title = path.stem if path else "Untitled"
        # Missing ``id`` (typical Obsidian import): reuse a ULID-shaped
        # filename when there is one and flag the assignment so
        # ``Vault.read_note`` can persist it.
        raw_id = meta.get("id")
        if raw_id:
            note_id = str(raw_id)
            id_assigned = False
        else:
            note_id = _id_from_filename(path) if path else new_id()
            id_assigned = True
        extra_meta = {k: v for k, v in meta.items() if k not in _CANONICAL_FRONTMATTER_KEYS}
        # Missing timestamps fall back to the file's, like the auto-fill
        # path: "now" would differ on every read, and the editor's save
        # compares updated_at against the copy it loaded (409 forever).
        created_at = meta.get("created_at") or (_iso_from_path_ctime(path) if path else now_iso())
        updated_at = meta.get("updated_at") or (_iso_from_path_mtime(path) if path else now_iso())
        return cls(
            id=note_id,
            title=str(meta.get("title") or fallback_title),
            body=body,
            tags=coerce_str_list(meta.get("tags")),
            aliases=coerce_str_list(meta.get("aliases")),
            created_at=str(created_at),
            updated_at=str(updated_at),
            source=_coerce_source(meta.get("source")),
            path=path,
            schema_version=schema_version,
            status=status,
            kind=kind,
            trashed_from=trashed_from,
            folder=folder,
            extra_meta=extra_meta,
            id_assigned=id_assigned,
        )


# --------------------------------------------------- frontmatter classifier


_ULID_PATTERN = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_YAML_KEY_PATTERN = re.compile(r"^[A-Za-z_][\w\-]*:\s*\S")
_FIRST_HEADING_PATTERN = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", re.MULTILINE)
_FmStatus = Literal["valid", "auto_filled", "corrupted"]
_BOM = "\ufeff"

_YAML_STR_TAG = "tag:yaml.org,2002:str"
# libyaml's loader parses ~8x faster than the pure-Python one; every link
# scan and reindex parses the frontmatter of every note.
try:
    from yaml import CSafeLoader as _SafeLoader
except ImportError:  # PyYAML built without libyaml
    from yaml import SafeLoader as _SafeLoader  # type: ignore[assignment]
# Tags YAML 1.1 resolves plain scalars to besides str.
_YAML_IMPLICIT_TAGS = frozenset(
    f"tag:yaml.org,2002:{name}" for name in ("bool", "int", "float", "null", "timestamp")
)


def _load_frontmatter_yaml(text: str) -> Any:
    """``yaml.safe_load``, except top-level keys stay the text the user wrote.

    YAML 1.1 reads plain keys such as ``2024-05-01``, ``1``, ``yes`` or
    ``on`` as date / int / bool. Kept that way they can't be serialized
    back (the dumper sorts keys, so mixed key types raise) and would not
    round-trip anyway (``yes`` would come back as ``true``). As strings
    they are re-emitted quoted, which every YAML reader (Obsidian's
    included) still sees as the same property name."""
    loader = _SafeLoader(text)
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        if isinstance(node, yaml.MappingNode):
            for key_node, _value_node in node.value:
                if isinstance(key_node, yaml.ScalarNode) and key_node.tag in _YAML_IMPLICIT_TAGS:
                    key_node.tag = _YAML_STR_TAG
        return loader.construct_document(node)  # type: ignore[no-untyped-call]
    finally:
        loader.dispose()


def _classify_frontmatter(
    raw_text: str,
) -> tuple[_FmStatus, dict[str, Any], str, str | None]:
    """Decide what state ``raw_text``'s frontmatter is in.

    Returns ``(status, metadata, body, corruption_detail)``:

    - ``status="valid"``: file has a well-formed ``---...---`` block;
      ``metadata`` is the parsed dict, ``body`` is the markdown after
      the closing marker, ``corruption_detail`` is ``None``.
    - ``status="auto_filled"``: file has no frontmatter markers and
      doesn't look like a damaged version of one; ``metadata={}``,
      ``body=raw_text``, ``corruption_detail=None``. The caller is
      expected to materialize defaults.
    - ``status="corrupted"``: file has frontmatter-shaped content
      but it's broken (missing opening ``---``, missing closing
      ``---``, or YAML parse error). ``body`` is everything after
      the broken block when we can identify it, otherwise the full
      file. ``corruption_detail`` carries a human-readable reason
      for the warning chip.
    """
    lines = raw_text.split("\n") if raw_text else []
    # Skip leading blank lines so a file with whitespace before
    # ``---`` still counts as having an opening marker.
    leading_blank = 0
    for line in lines:
        if line.strip():
            break
        leading_blank += 1

    if leading_blank >= len(lines):
        # Empty / whitespace-only file. No frontmatter; treat as
        # auto-fill (the user just dragged in a blank markdown).
        return ("auto_filled", {}, raw_text, None)

    first_content_line = lines[leading_blank].strip()

    if first_content_line == "---":
        # Has opening marker. Find the closing marker.
        close_idx: int | None = None
        for j in range(leading_blank + 1, len(lines)):
            if lines[j].strip() == "---":
                close_idx = j
                break
        if close_idx is None:
            return (
                "corrupted",
                {},
                raw_text,
                "frontmatter opens with '---' but never closes — "
                "knowlet can't tell where the metadata ends.",
            )
        yaml_text = "\n".join(lines[leading_blank + 1 : close_idx])
        try:
            parsed = _load_frontmatter_yaml(yaml_text)
        except yaml.YAMLError as exc:
            body = "\n".join(lines[close_idx + 1 :]).lstrip("\n")
            return (
                "corrupted",
                {},
                body,
                f"YAML parse error in frontmatter: {exc}",
            )
        if parsed is None:
            parsed = {}
        if not isinstance(parsed, dict):
            body = "\n".join(lines[close_idx + 1 :]).lstrip("\n")
            return (
                "corrupted",
                {},
                body,
                f"frontmatter is not a YAML mapping (got "
                f"{type(parsed).__name__}); knowlet expects key:value pairs.",
            )
        body = "\n".join(lines[close_idx + 1 :]).lstrip("\n")
        return ("valid", parsed, body, None)

    # No opening marker. Could be (a) damaged frontmatter where the
    # user deleted the opening ``---`` but left fields + closing
    # marker, or (b) a clean external markdown that just happens to
    # start with non-``---`` content.
    if _YAML_KEY_PATTERN.match(first_content_line):
        # First content line looks like a YAML key. Scan a window
        # for a stray ``---`` that would suggest damaged frontmatter.
        scan_until = min(leading_blank + 50, len(lines))
        for j in range(leading_blank + 1, scan_until):
            if lines[j].strip() == "---":
                body = "\n".join(lines[j + 1 :]).lstrip("\n")
                return (
                    "corrupted",
                    {},
                    body,
                    "frontmatter looks damaged — the opening '---' "
                    "marker is missing but a closing '---' was found.",
                )

    # Otherwise: pure body, no frontmatter intended. Auto-fill path.
    return ("auto_filled", {}, raw_text, None)


def frontmatter_with_assigned_id(raw_text: str, note: Note) -> str | None:
    """``raw_text`` with ``note.id`` added as a new key at the end of its
    frontmatter block, plus ``created_at`` / ``updated_at`` when the file
    has neither key. Everything else — comments, key order, quoting, the
    body — stays as written.

    The timestamps are pinned because ``note`` derived them from the
    file's own times, which the rewrite is about to move.

    Returns None when a splice isn't safe (no valid block, or a key that
    exists but is empty, e.g. ``id:``); callers then rewrite the whole
    frontmatter instead."""
    text = raw_text.removeprefix(_BOM)
    status, meta, body, _ = _classify_frontmatter(text)
    if status != "valid" or "id" in meta:
        return None
    fields: dict[str, str] = {"id": note.id}
    for key, value in (("created_at", note.created_at), ("updated_at", note.updated_at)):
        if key in meta:
            if not meta[key]:
                return None
        else:
            fields[key] = value
    lines, open_idx, close_idx = _frontmatter_bounds(text)
    eol = "\r" if lines[open_idx].endswith("\r") else ""
    added = [line + eol for line in _yaml_lines(fields)]
    patched = "\n".join(lines[:close_idx] + added + lines[close_idx:])
    return patched if _splice_is_exact(patched, meta, fields, body) else None


_TOP_LEVEL_ID_LINE = re.compile(r"^id\s*:")


def frontmatter_with_replaced_id(raw_text: str, note_id: str) -> str | None:
    """``raw_text`` with its top-level ``id:`` line replaced by
    ``note_id``; every other line stays as written. Returns None when
    that line can't be found unambiguously or the result doesn't parse
    back as expected; callers then rewrite the whole frontmatter."""
    text = raw_text.removeprefix(_BOM)
    status, meta, body, _ = _classify_frontmatter(text)
    if status != "valid" or "id" not in meta:
        return None
    lines, open_idx, close_idx = _frontmatter_bounds(text)
    hits = [i for i in range(open_idx + 1, close_idx) if _TOP_LEVEL_ID_LINE.match(lines[i])]
    if len(hits) != 1:
        return None
    eol = "\r" if lines[hits[0]].endswith("\r") else ""
    lines[hits[0]] = _yaml_lines({"id": note_id})[0] + eol
    patched = "\n".join(lines)
    return patched if _splice_is_exact(patched, meta, {"id": note_id}, body) else None


def _frontmatter_bounds(text: str) -> tuple[list[str], int, int]:
    """Lines of ``text`` (already classified "valid") and the indexes of
    its opening and closing ``---``."""
    lines = text.split("\n")
    open_idx = next(i for i, line in enumerate(lines) if line.strip())
    close_idx = next(j for j in range(open_idx + 1, len(lines)) if lines[j].strip() == "---")
    return lines, open_idx, close_idx


def _yaml_lines(fields: dict[str, str]) -> list[str]:
    dumped = yaml.safe_dump(fields, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return dumped.splitlines()


def _splice_is_exact(patched: str, meta: dict[str, Any], fields: dict[str, str], body: str) -> bool:
    """Trust a line-level edit only if it parses to exactly the old
    mapping updated with ``fields`` (a trailing block scalar, a flow-style
    mapping or a multi-line value could otherwise swallow or break it)."""
    status, new_meta, new_body, _ = _classify_frontmatter(patched)
    return status == "valid" and new_meta == {**meta, **fields} and new_body == body


def coerce_str_list(raw: Any) -> list[str]:
    """Normalize a frontmatter list field (``tags`` / ``aliases``) to
    ``list[str]``. YAML allows a scalar (``tags: physics``); ``list()``
    on a str would explode it into single characters."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple, set)):
        return [str(t) for t in raw if t is not None and str(t) != ""]
    return [str(raw)]


def _coerce_source(raw: Any) -> str | None:
    """``source`` is free text. An unquoted Obsidian link
    (``source: [[Some Paper]]``) parses as a nested list; turn it back
    into the text that was typed instead of leaking a list."""
    if raw is None or raw == "":
        return None
    return _source_text(raw)


def _source_text(raw: Any) -> str:
    if isinstance(raw, list):
        if len(raw) == 1 and isinstance(raw[0], list) and len(raw[0]) == 1:
            return f"[[{_source_text(raw[0][0])}]]"
        return ", ".join(_source_text(item) for item in raw)
    return str(raw)


def _id_from_filename(path: Path) -> str:
    """If the filename is already a ULID, reuse it; otherwise mint a
    fresh one. Lets ``foo-bar.md`` become a brand-new note while
    ``01ABC...XYZ.md`` (e.g. a knowlet-style file whose frontmatter
    got torched) keeps its original handle."""
    stem = path.stem
    if _ULID_PATTERN.match(stem):
        return stem
    return new_id()


def _stable_id_from_path(path: Path) -> str:
    """Like ``_id_from_filename``, but a non-ULID filename maps to an id
    derived from the file's path relative to its vault (the nearest
    ancestor holding ``.knowlet/``; the absolute path outside a vault).
    ULID-shaped, so it passes every id check a real ULID does."""
    if _ULID_PATTERN.match(path.stem):
        return path.stem
    resolved = path.resolve()
    key = resolved.as_posix()
    for parent in resolved.parents:
        if (parent / VAULT_MARKER_DIR).is_dir():
            key = resolved.relative_to(parent).as_posix()
            break
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    return str(ULID.from_bytes(digest[:16]))


def _first_heading(body: str) -> str | None:
    """Return the text of the first ``# heading`` in ``body``, or
    None if there isn't one. Used to seed ``title`` for auto-filled
    notes."""
    if not body:
        return None
    m = _FIRST_HEADING_PATTERN.search(body)
    return m.group(1).strip() if m else None


def _iso_from_path_mtime(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
    except OSError:
        return now_iso()
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_from_path_ctime(path: Path) -> str:
    try:
        # st_birthtime when available (macOS), else st_ctime.
        st = path.stat()
        ts = getattr(st, "st_birthtime", None) or st.st_ctime
    except OSError:
        return now_iso()
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
