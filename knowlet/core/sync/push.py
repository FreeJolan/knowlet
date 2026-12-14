"""Phase 2 E Slice 5.C — push local notes to Drive (ADR-0027).

Orchestrates the read+write+state dance for a single note:

1. Read sync_state.file_state for this entity_id.
2. If we've never seen it on Drive (no record / no drive_file_id):
   ``upload_new_file`` and persist (drive_file_id, etag).
3. If we have a record: ``update_file_with_etag`` conditional on
   ``last_known_etag``.
   - Success → persist new etag, dirty=0.
   - 412 ConflictDetected → return a ConflictReport so the caller
     can render the resolution UI; **don't** silently overwrite.

Keep in mind the trust boundary: this module assumes the caller has
already loaded valid credentials. It does NOT initiate OAuth, run
sync_pull, or hook the Vault.write_note autosave. Slice 5.C is
**explicit-trigger-only**; integration with autosave lands in 5.D
or later, with its own UX design.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from knowlet.core.note import Note, new_id, now_iso
from knowlet.core.sync.files import (
    DriveFile,
    RemoteVersionMismatchError,
    download_file,
    find_appdata_files_by_name,
    force_overwrite,
    get_file_metadata,
    update_file_conditional,
    upload_new_file,
)
from knowlet.core.sync.namespace import parse_scoped_appdata_name, scoped_appdata_name
from knowlet.core.sync.state import FileState, SyncStateStore
from knowlet.core.sync.tracked_files import (
    CONFIG_SNAPSHOT_ENTITY_TYPE,
    DIGEST_SOURCE_ENTITY_TYPE,
    RAW_INFO_ENTITY_TYPE,
    SYNCABLE_VAULT_FILE_ENTITY_TYPES,
    SYNCABLE_VAULT_FILE_PREFIXES,
    iter_syncable_vault_files,
    mime_type_for_entity_type,
)


@dataclass
class PushResult:
    """Returned from a successful push. ``created`` distinguishes
    first-upload from update so the CLI / UI can word success
    appropriately."""

    entity_type: str
    entity_id: str
    drive_file: DriveFile
    created: bool
    # True when a local/remote divergence was settled in favor of Drive:
    # the local file now holds the remote bytes (the replaced local copy
    # is in ``.knowlet/backups``). Callers refresh anything cached from it.
    pulled_remote: bool = False


@dataclass
class ConflictReport:
    """Returned from ``push_note`` when the remote version has moved
    since our last-known revision. The caller — CLI today, UI later —
    presents the user with both versions and resolves via
    ``resolve_conflict``."""

    entity_type: str
    entity_id: str
    drive_file_id: str
    expected_revision: str
    local_bytes: bytes
    remote_bytes: bytes
    remote_metadata: DriveFile


class NoteFileMissingError(FileNotFoundError):
    """The Note row pointed at a vault path that no longer exists.
    Means the caller deleted the Note locally but didn't clean up
    sync_state. Surface explicitly."""


class AttachmentFileMissingError(FileNotFoundError):
    """An attachment row pointed at a vault path that no longer exists.
    Means the binary was deleted locally between sweep and push."""


class SyncedFileMissingError(FileNotFoundError):
    """A non-note vault data file disappeared before the drainer pushed it."""


# Attachments are immutable: the filename is a ULID assigned at
# creation, the bytes never change. So we only need first-push (no
# update / conflict path). Two devices can't collide on a filename
# because ULIDs are time + random.
ATTACHMENT_ENTITY_TYPE = "attachment"
NOTE_ENTITY_TYPE = "note"
SYNCED_JSON_ENTITY_TYPES = {
    DIGEST_SOURCE_ENTITY_TYPE,
    RAW_INFO_ENTITY_TYPE,
}
_APPDATA_NAME_PREFIX = {
    NOTE_ENTITY_TYPE: "note__",
    ATTACHMENT_ENTITY_TYPE: "attachment__",
    **SYNCABLE_VAULT_FILE_PREFIXES,
}


# ----------------------------------------------------- core ops


def push_note(
    *,
    service: Any,
    state: SyncStateStore,
    note: Note,
) -> PushResult | ConflictReport:
    """Push one Note. Returns either a PushResult (success) or a
    ConflictReport (412 — user must resolve)."""
    if note.path is None or not note.path.exists():
        raise NoteFileMissingError(f"Note {note.id} has no on-disk path; cannot push.")
    # Snapshot the on-disk bytes before the slow network call so a save
    # landing mid-upload keeps the row dirty instead of being marked synced.
    disk_before = _read_bytes_or_none(note.path)
    # Upload exactly what ``disk_before`` holds: the caller parsed ``note``
    # earlier, and a save landing in between would otherwise be marked
    # synced (changed_during_push compares later reads) without ever
    # reaching Drive.
    content = _note_upload_bytes(note, disk_before)
    record = state.get_file_state(NOTE_ENTITY_TYPE, note.id)
    name = drive_appdata_name(NOTE_ENTITY_TYPE, note.path.name, vault_root=state.vault_root)
    if record is None or not record.drive_file_id:
        # A previous attempt may have created the Drive file and then lost
        # the response (timeout / crash before the row was written).
        # appData allows duplicate names, so creating again would fork the
        # note into two Drive files that preflight keeps swapping between.
        existing = _reconcile_existing_first_push(
            service,
            state=state,
            note_id=note.id,
            name=name,
            content=content,
        )
        if existing is not None:
            if isinstance(existing, ConflictReport):
                return existing
            _record_push_success(
                state,
                entity_type=NOTE_ENTITY_TYPE,
                entity_id=note.id,
                drive_file=existing,
                changed_during_push=_read_bytes_or_none(note.path) != disk_before,
            )
            return PushResult(
                entity_type=NOTE_ENTITY_TYPE,
                entity_id=note.id,
                drive_file=existing,
                created=False,
            )
        # First push: create in the hidden appDataFolder (per 5.C.1).
        # Without an explicit parent on drive.appdata scope, Drive
        # 403s — the file MUST live in the appDataFolder.
        from knowlet.core.sync.oauth import APPDATA_FOLDER

        df = upload_new_file(
            service,
            name=name,
            content=content,
            parent_folder_id=APPDATA_FOLDER,
        )
        _record_push_success(
            state,
            entity_type=NOTE_ENTITY_TYPE,
            entity_id=note.id,
            drive_file=df,
            changed_during_push=_read_bytes_or_none(note.path) != disk_before,
        )
        return PushResult(
            entity_type=NOTE_ENTITY_TYPE,
            entity_id=note.id,
            drive_file=df,
            created=True,
        )
    # Update path: conditional on last-known head revision id.
    # The column is named `last_known_etag` for historical reasons;
    # since Drive v3 dropped the etag field, it now stores
    # headRevisionId values.
    if not record.last_known_etag:
        # Drive ID exists but we lost the cursor — fetch current
        # metadata to bootstrap. Graceful recovery from a corrupt
        # sync_state; we don't blindly overwrite.
        record_meta = get_file_metadata(service, record.drive_file_id)
        if not record_meta.head_revision_id:
            raise RuntimeError(
                f"Drive returned no headRevisionId for "
                f"{record.drive_file_id}; can't do conditional update."
            )
        expected = record_meta.head_revision_id
    else:
        expected = record.last_known_etag
    try:
        df = update_file_conditional(
            service,
            file_id=record.drive_file_id,
            content=content,
            expected_revision=expected,
            name=name,
        )
    except RemoteVersionMismatchError:
        # Build the conflict report — fetch remote bytes + metadata
        # so the caller has everything it needs to render UI.
        remote_meta = get_file_metadata(service, record.drive_file_id)
        remote_content = download_file(service, record.drive_file_id)
        return ConflictReport(
            entity_type=NOTE_ENTITY_TYPE,
            entity_id=note.id,
            drive_file_id=record.drive_file_id,
            expected_revision=expected,
            local_bytes=content,
            remote_bytes=remote_content,
            remote_metadata=remote_meta,
        )
    _record_push_success(
        state,
        entity_type=NOTE_ENTITY_TYPE,
        entity_id=note.id,
        drive_file=df,
        changed_during_push=_read_bytes_or_none(note.path) != disk_before,
    )
    return PushResult(
        entity_type=NOTE_ENTITY_TYPE,
        entity_id=note.id,
        drive_file=df,
        created=False,
    )


# Stored as ``last_known_etag`` when a note is bound to a Drive file it
# shares no known common revision with (first push found a divergent
# same-name copy). It never equals a real headRevisionId, so the next
# conditional push raises a conflict instead of silently overwriting.
UNKNOWN_BASE_REVISION = "knowlet:unknown-base-revision"


def _reconcile_existing_first_push(
    service: Any,
    *,
    state: SyncStateStore,
    note_id: str,
    name: str,
    content: bytes,
) -> DriveFile | ConflictReport | None:
    """Look for live appData files already named ``name``.

    - None of them → None (caller uploads a new file).
    - One with byte-identical content → that file (adopt it).
    - Otherwise → ConflictReport against the most recently modified
      copy, with the row bound to it under ``UNKNOWN_BASE_REVISION``
      so the conflict is resolvable through the normal merge paths.
    """
    candidates = find_appdata_files_by_name(service, name)
    if not candidates:
        return None
    candidates.sort(key=lambda f: f.modified_time or "", reverse=True)
    downloaded = [(candidate, download_file(service, candidate.id)) for candidate in candidates]
    for candidate, remote in downloaded:
        if remote == content:
            return candidate
    newest, newest_bytes = downloaded[0]
    current = state.get_file_state(NOTE_ENTITY_TYPE, note_id)
    state.upsert_file_state(
        FileState(
            entity_type=NOTE_ENTITY_TYPE,
            entity_id=note_id,
            drive_file_id=newest.id,
            last_known_etag=UNKNOWN_BASE_REVISION,
            last_synced_at=current.last_synced_at if current else None,
            dirty=True,
            delete_intent=current.delete_intent if current else None,
        )
    )
    return ConflictReport(
        entity_type=NOTE_ENTITY_TYPE,
        entity_id=note_id,
        drive_file_id=newest.id,
        expected_revision=UNKNOWN_BASE_REVISION,
        local_bytes=content,
        remote_bytes=newest_bytes,
        remote_metadata=newest,
    )


def _record_push_success(
    state: SyncStateStore,
    *,
    entity_type: str,
    entity_id: str,
    drive_file: DriveFile,
    changed_during_push: bool,
) -> None:
    """Advance the row to the revision just uploaded.

    ``dirty`` only clears when the local file is unchanged since it was
    read for this push; a save that landed during the upload keeps the
    row queued so its content is not mistaken for synced. A delete
    intent recorded during the upload is preserved."""
    current = state.get_file_state(entity_type, entity_id)
    delete_intent = current.delete_intent if current else None
    state.upsert_file_state(
        FileState(
            entity_type=entity_type,
            entity_id=entity_id,
            drive_file_id=drive_file.id,
            last_known_etag=drive_file.head_revision_id,
            last_synced_at=now_iso(),
            dirty=changed_during_push and delete_intent is None,
            delete_intent=delete_intent,
        )
    )


def _read_bytes_or_none(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _note_upload_bytes(note: Note, raw: bytes | None) -> bytes:
    """Serialize the note as stored in ``raw`` (the on-disk bytes).

    The Note is re-parsed from ``raw`` so the upload matches the bytes
    the push compares against. Identity and the path-derived ``folder``
    hint still come from ``note``: callers force the tracked id and
    stamp the folder, and Drive appData is flat, so the hint must travel
    in frontmatter. Bytes that aren't UTF-8 fall back to ``note``."""
    if raw is None:
        return note.to_markdown().encode("utf-8")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return note.to_markdown().encode("utf-8")
    # Same newline handling as Note.from_file (universal newlines).
    on_disk = Note.from_text(text.replace("\r\n", "\n").replace("\r", "\n"), path=note.path)
    on_disk.id = note.id
    on_disk.folder = note.folder
    return on_disk.to_markdown().encode("utf-8")


# ----------------------------------------------------- attachments (#121)


def push_attachment(
    *,
    service: Any,
    state: SyncStateStore,
    filename: str,
    path: Path,
) -> PushResult:
    """Push one attachment binary to Drive's appData folder.

    Attachments are immutable (ULID filename + never-edited bytes),
    so there's no update or conflict path — only first-push. If
    sync_state already has a drive_file_id for this filename, this
    is a no-op (returns a PushResult with ``created=False`` and the
    existing record). Otherwise it uploads and records.
    """
    import mimetypes

    from knowlet.core.sync.oauth import APPDATA_FOLDER

    if not path.exists():
        raise AttachmentFileMissingError(f"Attachment {filename} missing at {path}")
    record = state.get_file_state(ATTACHMENT_ENTITY_TYPE, filename)
    if record is not None and record.drive_file_id:
        # Already pushed — idempotent return. Build a minimal
        # DriveFile shell so the caller's surface matches the
        # first-push path; we don't have the full metadata cached
        # but the drainer just needs the id.
        df = DriveFile(
            id=record.drive_file_id,
            name=filename,
            mime_type="",
            modified_time=None,
            head_revision_id=record.last_known_etag,
        )
        return PushResult(
            entity_type=ATTACHMENT_ENTITY_TYPE,
            entity_id=filename,
            drive_file=df,
            created=False,
        )
    content = path.read_bytes()
    # Best-effort mime detection from filename. Drive doesn't strictly
    # care (it stores bytes either way), but a correct mime makes the
    # files browsable in Drive's web UI if a future scope upgrade ever
    # surfaces them.
    mime, _ = mimetypes.guess_type(filename)
    name = drive_appdata_name(ATTACHMENT_ENTITY_TYPE, filename, vault_root=state.vault_root)
    # appData allows duplicate names: another device (or a first push
    # whose response was lost) may already have uploaded this file.
    existing = find_appdata_files_by_name(service, name)
    if existing:
        return _settle_with_existing_copies(
            service,
            state=state,
            entity_type=ATTACHMENT_ENTITY_TYPE,
            entity_id=filename,
            path=path,
            content=content,
            candidates=existing,
            mime_type=mime or "application/octet-stream",
            name=name,
        )
    df = upload_new_file(
        service,
        name=name,
        content=content,
        mime_type=mime or "application/octet-stream",
        parent_folder_id=APPDATA_FOLDER,
    )
    state.upsert_file_state(
        FileState(
            entity_type=ATTACHMENT_ENTITY_TYPE,
            entity_id=filename,
            drive_file_id=df.id,
            last_known_etag=df.head_revision_id,
            last_synced_at=now_iso(),
            dirty=False,
        )
    )
    return PushResult(
        entity_type=ATTACHMENT_ENTITY_TYPE,
        entity_id=filename,
        drive_file=df,
        created=True,
    )


# ----------------------------------------------------- synced JSON files


def drive_appdata_name(
    entity_type: str,
    entity_id: str,
    *,
    vault_root: Path | None = None,
) -> str:
    """Drive appData is flat; prefix file names by logical type."""
    prefix = _APPDATA_NAME_PREFIX.get(entity_type)
    if prefix is None:
        raise ValueError(f"unsupported synced file entity_type: {entity_type!r}")
    if vault_root is not None:
        return scoped_appdata_name(vault_root, prefix, entity_id)
    return f"{prefix}{entity_id}"


def appdata_entity_from_drive_name(
    name: str,
    *,
    vault_root: Path,
    allow_legacy_flat_json: bool = False,
) -> tuple[str, str] | None:
    scoped = parse_scoped_appdata_name(
        name,
        vault_root=vault_root,
        type_prefixes=_APPDATA_NAME_PREFIX,
    )
    if scoped is not None:
        entity_id = scoped.entity_id
        if scoped.entity_type == NOTE_ENTITY_TYPE and entity_id.endswith(".md"):
            entity_id = entity_id[:-3]
        return scoped.entity_type, entity_id
    if allow_legacy_flat_json:
        return synced_json_entity_from_drive_name(name)
    return None


def synced_json_entity_from_drive_name(name: str) -> tuple[str, str] | None:
    for entity_type, prefix in _APPDATA_NAME_PREFIX.items():
        if entity_type not in SYNCED_JSON_ENTITY_TYPES:
            continue
        if name.startswith(prefix):
            entity_id = name[len(prefix) :]
            if entity_id:
                return entity_type, entity_id
    return None


def push_vault_file(
    *,
    service: Any,
    state: SyncStateStore,
    entity_type: str,
    entity_id: str,
    path: Path,
) -> PushResult:
    """Push a syncable non-note vault data file to Drive appData."""
    from knowlet.core.sync.oauth import APPDATA_FOLDER

    if entity_type not in SYNCABLE_VAULT_FILE_ENTITY_TYPES:
        raise ValueError(f"unsupported synced file entity_type: {entity_type!r}")
    if not path.exists():
        raise SyncedFileMissingError(f"{entity_type} {entity_id} missing at {path}")

    content = path.read_bytes()
    mime_type = mime_type_for_entity_type(entity_type)
    name = drive_appdata_name(entity_type, entity_id, vault_root=state.vault_root)
    record = state.get_file_state(entity_type, entity_id)
    if record is None or not record.drive_file_id:
        # Single-instance files (favorites, quick actions, profile…) are
        # routinely created on several devices; a lost first-push
        # response leaves a copy too. Reuse it rather than fork the file
        # into two Drive copies that preflight keeps swapping between.
        existing = find_appdata_files_by_name(service, name)
        if existing:
            return _settle_with_existing_copies(
                service,
                state=state,
                entity_type=entity_type,
                entity_id=entity_id,
                path=path,
                content=content,
                candidates=existing,
                mime_type=mime_type,
                name=name,
            )
        df = upload_new_file(
            service,
            name=name,
            content=content,
            mime_type=mime_type,
            parent_folder_id=APPDATA_FOLDER,
        )
        _record_push_success(
            state,
            entity_type=entity_type,
            entity_id=entity_id,
            drive_file=df,
            changed_during_push=_read_bytes_or_none(path) != content,
        )
        return PushResult(
            entity_type=entity_type,
            entity_id=entity_id,
            drive_file=df,
            created=True,
        )

    expected = record.last_known_etag
    if not expected:
        record_meta = get_file_metadata(service, record.drive_file_id)
        if not record_meta.head_revision_id:
            raise RuntimeError(
                f"Drive returned no headRevisionId for {record.drive_file_id}; "
                "can't do conditional update."
            )
        expected = record_meta.head_revision_id
    try:
        df = update_file_conditional(
            service,
            file_id=record.drive_file_id,
            content=content,
            expected_revision=expected,
            mime_type=mime_type,
            name=name,
        )
    except RemoteVersionMismatchError:
        # Another device wrote this file since our last sync. There is no
        # merge UI for these files, and retrying the same conditional
        # update would fail forever: settle it here.
        return _settle_with_existing_copies(
            service,
            state=state,
            entity_type=entity_type,
            entity_id=entity_id,
            path=path,
            content=content,
            candidates=[get_file_metadata(service, record.drive_file_id)],
            mime_type=mime_type,
            name=name,
        )
    _record_push_success(
        state,
        entity_type=entity_type,
        entity_id=entity_id,
        drive_file=df,
        changed_during_push=_read_bytes_or_none(path) != content,
    )
    return PushResult(
        entity_type=entity_type,
        entity_id=entity_id,
        drive_file=df,
        created=False,
    )


def _settle_with_existing_copies(
    service: Any,
    *,
    state: SyncStateStore,
    entity_type: str,
    entity_id: str,
    path: Path,
    content: bytes,
    candidates: list[DriveFile],
    mime_type: str,
    name: str,
) -> PushResult:
    """Reconcile a non-note file with Drive copies it diverged from.

    - A copy with identical bytes is adopted (nothing is uploaded).
    - Otherwise the newest copy and the local file are compared by
      modification time and the later writer wins: the local file
      overwrites that Drive copy, or the Drive bytes replace the local
      file. The losing side is kept in ``.knowlet/backups`` first, and
      nothing is overwritten if that backup can't be written.
    """
    candidates = sorted(candidates, key=lambda f: f.modified_time or "", reverse=True)
    downloaded = [(c, download_file(service, c.id)) for c in candidates]
    for candidate, remote_bytes in downloaded:
        if remote_bytes == content:
            _record_push_success(
                state,
                entity_type=entity_type,
                entity_id=entity_id,
                drive_file=candidate,
                changed_during_push=_read_bytes_or_none(path) != content,
            )
            return PushResult(
                entity_type=entity_type,
                entity_id=entity_id,
                drive_file=candidate,
                created=False,
            )
    remote, remote_bytes = downloaded[0]
    from knowlet.core.backups import BackupStore

    backups = BackupStore(state.vault_root)
    current = _read_bytes_or_none(path)
    if current is None:
        if entity_type == ATTACHMENT_ENTITY_TYPE:
            raise AttachmentFileMissingError(f"Attachment {entity_id} missing at {path}")
        raise SyncedFileMissingError(f"{entity_type} {entity_id} missing at {path}")
    # A save since ``content`` was read makes the local copy the latest.
    local_wins = current != content or _local_is_newer(path, remote)
    content = current
    if local_wins:
        if backups.backup_bytes(entity_type, entity_id, remote_bytes, suffix=path.suffix) is None:
            raise OSError(
                f"could not back up the Drive copy of {entity_type}/{entity_id}; not overwriting it"
            )
        if not remote.head_revision_id:
            raise RuntimeError(f"Drive returned no headRevisionId for {remote.id}")
        df = update_file_conditional(
            service,
            file_id=remote.id,
            content=content,
            expected_revision=remote.head_revision_id,
            mime_type=mime_type,
            name=name,
        )
        _record_push_success(
            state,
            entity_type=entity_type,
            entity_id=entity_id,
            drive_file=df,
            changed_during_push=_read_bytes_or_none(path) != content,
        )
        return PushResult(
            entity_type=entity_type, entity_id=entity_id, drive_file=df, created=False
        )

    if backups.backup_before_overwrite(entity_type, entity_id, path) is None:
        raise OSError(f"could not back up {path}; not replacing it with the Drive copy")
    tmp = path.with_name(f".{path.name}.sync-tmp")
    tmp.write_bytes(remote_bytes)
    tmp.replace(path)
    if entity_type == CONFIG_SNAPSHOT_ENTITY_TYPE:
        # config.toml is derived from the snapshot on pull; leaving it
        # stale would push the old settings back on the next save.
        from knowlet.config import apply_synced_config_snapshot

        apply_synced_config_snapshot(state.vault_root)
    row = state.get_file_state(entity_type, entity_id)
    state.upsert_file_state(
        FileState(
            entity_type=entity_type,
            entity_id=entity_id,
            drive_file_id=remote.id,
            last_known_etag=remote.head_revision_id,
            last_synced_at=now_iso(),
            dirty=False,
            delete_intent=row.delete_intent if row else None,
        )
    )
    return PushResult(
        entity_type=entity_type,
        entity_id=entity_id,
        drive_file=remote,
        created=False,
        pulled_remote=True,
    )


def _local_is_newer(path: Path, remote: DriveFile) -> bool:
    """Last-writer-wins tiebreak: local mtime vs Drive ``modifiedTime``.
    Local wins ties and an unknown remote time (it is the edit being
    pushed right now)."""
    if not remote.modified_time:
        return True
    try:
        remote_ts = _iso_seconds_to_epoch(remote.modified_time)
        local_ts = path.stat().st_mtime
    except (OSError, ValueError):
        return True
    return local_ts >= remote_ts


def push_syncable_vault_files(
    *,
    service: Any,
    state: SyncStateStore,
    vault_root: Path | None = None,
) -> list[PushResult]:
    """Push every currently existing syncable non-note vault data file."""
    root = vault_root or state.vault_root
    results: list[PushResult] = []
    for item in iter_syncable_vault_files(root):
        results.append(
            push_vault_file(
                service=service,
                state=state,
                entity_type=item.entity_type,
                entity_id=item.entity_id,
                path=item.path,
            )
        )
    return results


# ----------------------------------------------------- conflict resolution


def resolve_use_mine(
    *,
    service: Any,
    state: SyncStateStore,
    conflict: ConflictReport,
) -> PushResult:
    """User picked "use my version, overwrite remote". Force update
    without If-Match — this is the explicit "I know I'm clobbering"
    exit. The remote file's prior contents are still recoverable
    via Drive's native version history (30 days)."""
    df = force_overwrite(
        service,
        file_id=conflict.drive_file_id,
        content=conflict.local_bytes,
    )
    state.upsert_file_state(
        FileState(
            entity_type=conflict.entity_type,
            entity_id=conflict.entity_id,
            drive_file_id=df.id,
            last_known_etag=df.head_revision_id,
            last_synced_at=now_iso(),
            dirty=False,
        )
    )
    return PushResult(
        entity_type=conflict.entity_type,
        entity_id=conflict.entity_id,
        drive_file=df,
        created=False,
    )


def resolve_use_remote(
    *,
    state: SyncStateStore,
    conflict: ConflictReport,
    local_path: Path,
) -> None:
    """User picked "use remote, drop my version". Overwrite the
    local file with the remote bytes; sync_state advances to the
    remote etag. The discarded local bytes are first copied into
    ``.knowlet/backups/<entity_type>/`` (Slice 4.E store) so this is
    reversible; if that copy cannot be made, nothing is overwritten.

    NOTE: Vault.write_note's audit log semantics are NOT used here —
    the local-side change is "I'm accepting Drive's truth", not a user
    edit, so we write the raw remote bytes (tmp + rename) directly."""
    from knowlet.core.backups import BackupStore

    if local_path.exists():
        backup = BackupStore(state.vault_root).backup_before_overwrite(
            conflict.entity_type,
            conflict.entity_id,
            local_path,
        )
        if backup is None:
            raise OSError(
                f"could not back up {local_path} before replacing it with the "
                "remote version; local file left untouched"
            )
    tmp = local_path.with_suffix(local_path.suffix + ".tmp")
    tmp.write_bytes(conflict.remote_bytes)
    tmp.replace(local_path)
    state.upsert_file_state(
        FileState(
            entity_type=conflict.entity_type,
            entity_id=conflict.entity_id,
            drive_file_id=conflict.drive_file_id,
            last_known_etag=conflict.remote_metadata.head_revision_id,
            last_synced_at=now_iso(),
            dirty=False,
        )
    )


def resolve_with_merge(
    *,
    service: Any,
    state: SyncStateStore,
    note_id: str,
    drive_file_id: str,
    local_path: Path,
    merged_bytes: bytes,
    expected_revision: str | None = None,
) -> PushResult:
    """User manually merged local + remote in the merge editor (S5).
    Write the merged bytes atomically to ``local_path`` and force-push
    them to Drive — both halves of the conflict are now obsolete, the
    merge IS the new truth.

    ``expected_revision`` is the Drive revision the merge was built
    from. When given, the upload is conditional on it and raises
    ``RemoteVersionMismatchError`` (nothing written locally) if Drive
    moved while the merge editor was open, so that newer remote edit is
    merged too instead of being overwritten.

    "Force" because we've already shown the user both versions; this
    is the explicit "I have looked at both and chosen this synthesis"
    exit, equivalent to ``resolve_use_mine`` after the user composed
    a hybrid. Drive's native version history (30 days) keeps both
    pre-merge versions recoverable if the merge needs unwinding.

    Local mtime is pinned to ``last_synced_at`` exactly (mirroring
    ``pull_note_to_local``) so the post-merge note shows up as
    ``synced`` on the next status poll without flickering through
    ``conflict``.
    """
    import os

    if expected_revision is not None:
        df = update_file_conditional(
            service,
            file_id=drive_file_id,
            content=merged_bytes,
            expected_revision=expected_revision,
        )
    else:
        df = force_overwrite(
            service,
            file_id=drive_file_id,
            content=merged_bytes,
        )
    local_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = local_path.with_suffix(local_path.suffix + ".tmp")
    tmp.write_bytes(merged_bytes)
    tmp.replace(local_path)

    synced_iso = now_iso()
    synced_epoch = _iso_seconds_to_epoch(synced_iso)
    with suppress(OSError):
        os.utime(local_path, (synced_epoch, synced_epoch))

    state.upsert_file_state(
        FileState(
            entity_type=NOTE_ENTITY_TYPE,
            entity_id=note_id,
            drive_file_id=df.id,
            last_known_etag=df.head_revision_id,
            last_synced_at=synced_iso,
            dirty=False,
        )
    )
    return PushResult(
        entity_type=NOTE_ENTITY_TYPE,
        entity_id=note_id,
        drive_file=df,
        created=False,
    )


def _iso_seconds_to_epoch(iso: str) -> float:
    """Internal: parse the second-precision ISO emitted by
    ``now_iso()``. Duplicated from status/pull to avoid a tangle of
    cross-imports between push.py and the read-side modules."""
    from datetime import datetime as _dt

    s = iso.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return _dt.fromisoformat(s).timestamp()


def resolve_keep_both(
    *,
    state: SyncStateStore,
    conflict: ConflictReport,
    local_path: Path,
    device_label: str,
) -> Path:
    """User picked "preserve both" — write the remote version as a
    sibling conflict copy, leave the local untouched. Returns the
    path the conflict copy was written to.

    Naming: ``<stem> (conflict from <device>) <ts>.<ext>``. Distinct
    enough to be obvious in Finder; close enough to the original that
    a sort groups them together.

    The copy is a separate note: when the remote bytes parse as a note
    it is re-stamped with a fresh id, because two vault files sharing
    one id make reindex / push resolve the id to either file.
    """
    ts = now_iso().replace(":", "-")
    label_safe = device_label.replace("/", "-").replace(" ", "_")
    conflict_path = _unique_sibling(
        local_path.parent,
        f"{local_path.stem} (conflict from {label_safe}) {ts}",
        local_path.suffix,
    )
    tmp = conflict_path.with_name(conflict_path.name + ".tmp")
    tmp.write_bytes(_as_independent_note_copy(conflict.remote_bytes, path=conflict_path))
    tmp.replace(conflict_path)
    # The local stays untouched + advances to the remote's etag —
    # next push will reconcile our version against where the remote
    # is now (the "we just split the timeline" state). The conflict
    # copy is the user's manual-merge fodder.
    state.upsert_file_state(
        FileState(
            entity_type=conflict.entity_type,
            entity_id=conflict.entity_id,
            drive_file_id=conflict.drive_file_id,
            last_known_etag=conflict.remote_metadata.head_revision_id,
            last_synced_at=now_iso(),
            dirty=True,  # local still has un-pushed changes!
        )
    )
    return conflict_path


def _unique_sibling(parent: Path, stem: str, suffix: str) -> Path:
    candidate = parent / f"{stem}{suffix}"
    counter = 1
    while candidate.exists():
        candidate = parent / f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


def _as_independent_note_copy(raw: bytes, *, path: Path) -> bytes:
    """Re-serialize ``raw`` with a new note id when its frontmatter
    declares one. Anything else (non-UTF-8, no / broken frontmatter, no
    ``id`` key) carries no id that could collide and is kept verbatim."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw
    copy = Note.from_text(text, path=path)
    if copy.frontmatter_status != "valid" or copy.id_assigned:
        return raw
    copy.id = new_id()
    return copy.to_markdown().encode("utf-8")
