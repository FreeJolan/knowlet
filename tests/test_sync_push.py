"""Phase 2 E Slice 5.C — push orchestration (ADR-0027).

Mocks the Drive Files API entirely (the wrapper is exercised in
test_sync_files.py). Verifies the state machine + conflict capture +
resolution paths.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from knowlet.core.note import Note, new_id
from knowlet.core.sync.files import DriveFile
from knowlet.core.sync.push import (
    ATTACHMENT_ENTITY_TYPE,
    DIGEST_SOURCE_ENTITY_TYPE,
    AttachmentFileMissingError,
    ConflictReport,
    PushResult,
    drive_appdata_name,
    push_attachment,
    push_note,
    push_syncable_vault_files,
    push_vault_file,
    resolve_keep_both,
    resolve_use_mine,
    resolve_use_remote,
)
from knowlet.core.sync.state import FileState, SyncStateStore
from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE, USER_PROFILE_ENTITY_TYPE
from knowlet.core.vault import Vault


def _vault_with_note(tmp_path: Path) -> tuple[Vault, Note]:
    root = tmp_path / "v"
    root.mkdir()
    v = Vault(root)
    v.init_layout()
    n = Note(id=new_id(), title="alpha", body="local-v1")
    v.write_note(n)
    return v, n


def _drive_file(*, id_: str = "FID-1", revision: str = "rev-1") -> DriveFile:
    return DriveFile(
        id=id_,
        name="alpha.md",
        mime_type="text/markdown",
        modified_time="2026-05-10T12:00:00Z",
        head_revision_id=revision,
    )


# ----------------------------------------------------- first push (create)


def test_push_first_time_uploads_and_records(tmp_path: Path) -> None:
    vault, note = _vault_with_note(tmp_path)
    state = SyncStateStore(vault.root)
    try:
        with (
            patch(
                "knowlet.core.sync.push.upload_new_file",
                return_value=_drive_file(),
            ) as up,
            patch("knowlet.core.sync.push.find_appdata_files_by_name", return_value=[]),
        ):
            result = push_note(service=object(), state=state, note=note)
        assert isinstance(result, PushResult)
        assert result.created is True
        assert result.drive_file.id == "FID-1"
        # State recorded.
        rec = state.get_file_state("note", note.id)
        assert rec is not None
        assert rec.drive_file_id == "FID-1"
        assert rec.last_known_etag == "rev-1"
        assert rec.dirty is False
        # The upload was called with the note's bytes.
        kwargs = up.call_args.kwargs
        assert kwargs["content"] == note.path.read_bytes()
        # 5.C.1: first push must land in the hidden appDataFolder,
        # NOT in the user's main Drive root. Without a parent under
        # drive.appdata scope the Drive API 403s.
        assert kwargs["parent_folder_id"] == "appDataFolder"
        assert kwargs["name"] == drive_appdata_name(
            "note",
            note.path.name,
            vault_root=vault.root,
        )
    finally:
        state.close()


def test_push_note_serializes_runtime_folder_hint(tmp_path: Path) -> None:
    """Drive appData is flat, so folder layout must ride inside the note body.

    The drainer sets ``note.folder`` from the current filesystem path just
    before push. ``push_note`` must serialize that in-memory note instead of
    uploading stale on-disk bytes that may not yet contain a folder field.
    """
    root = tmp_path / "v"
    root.mkdir()
    vault = Vault(root)
    vault.init_layout()
    note = Note(id=new_id(), title="nested", body="local-v1")
    path = vault.write_note(note, folder="projects/ai")
    assert "folder:" not in path.read_text(encoding="utf-8")

    pushed_note = Note.from_file(path)
    pushed_note.folder = vault.folder_of(path)
    state = SyncStateStore(vault.root)
    try:
        with (
            patch(
                "knowlet.core.sync.push.upload_new_file",
                return_value=_drive_file(),
            ) as up,
            patch("knowlet.core.sync.push.find_appdata_files_by_name", return_value=[]),
        ):
            push_note(service=object(), state=state, note=pushed_note)
        content = up.call_args.kwargs["content"].decode("utf-8")
        assert "folder: projects/ai" in content
    finally:
        state.close()


def test_drive_appdata_name_scopes_names_by_vault_id(tmp_path: Path) -> None:
    left = Vault(tmp_path / "left")
    right = Vault(tmp_path / "right")
    left.init_layout()
    right.init_layout()

    left_name = drive_appdata_name("note", "01NOTE.md", vault_root=left.root)
    right_name = drive_appdata_name("note", "01NOTE.md", vault_root=right.root)

    assert left_name != right_name
    assert left_name.endswith("__note__01NOTE.md")
    assert right_name.endswith("__note__01NOTE.md")


# ----------------------------------------------------- update (clean)


def test_push_subsequent_uses_conditional_update(tmp_path: Path) -> None:
    vault, note = _vault_with_note(tmp_path)
    state = SyncStateStore(vault.root)
    try:
        # Pre-seed sync_state with a previous push.
        state.upsert_file_state(
            FileState(
                entity_type="note",
                entity_id=note.id,
                drive_file_id="FID-1",
                last_known_etag="rev-1",
                last_synced_at="2026-05-10T00:00:00Z",
                dirty=True,
            )
        )
        with patch(
            "knowlet.core.sync.push.update_file_conditional",
            return_value=_drive_file(revision="rev-2"),
        ) as upd:
            result = push_note(service=object(), state=state, note=note)
        assert isinstance(result, PushResult)
        assert result.created is False
        kwargs = upd.call_args.kwargs
        assert kwargs["expected_revision"] == "rev-1"
        assert kwargs["name"] == drive_appdata_name(
            "note",
            note.path.name,
            vault_root=vault.root,
        )
        # State advanced.
        rec = state.get_file_state("note", note.id)
        assert rec is not None
        assert rec.last_known_etag == "rev-2"
        assert rec.dirty is False
    finally:
        state.close()


# ----------------------------------------------------- conflict path


def test_push_remote_moved_returns_conflict_report(tmp_path: Path) -> None:
    _vault, note = _vault_with_note(tmp_path)
    state = SyncStateStore(tmp_path)
    try:
        state.upsert_file_state(
            FileState(
                entity_type="note",
                entity_id=note.id,
                drive_file_id="FID-1",
                last_known_etag="rev-stale",
                last_synced_at="2026-05-10T00:00:00Z",
                dirty=True,
            )
        )
        from knowlet.core.sync.files import RemoteVersionMismatchError

        with (
            patch(
                "knowlet.core.sync.push.update_file_conditional",
                side_effect=RemoteVersionMismatchError(
                    file_id="FID-1",
                    expected_revision="rev-stale",
                    actual_revision="rev-remote",
                ),
            ),
            patch(
                "knowlet.core.sync.push.get_file_metadata",
                return_value=_drive_file(revision="rev-remote"),
            ),
            patch(
                "knowlet.core.sync.push.download_file",
                return_value=b"REMOTE-BYTES",
            ),
        ):
            result = push_note(service=object(), state=state, note=note)
        assert isinstance(result, ConflictReport)
        assert result.entity_id == note.id
        assert result.expected_revision == "rev-stale"
        assert result.local_bytes == note.path.read_bytes()
        assert result.remote_bytes == b"REMOTE-BYTES"
        assert result.remote_metadata.head_revision_id == "rev-remote"
        # State NOT advanced (still dirty; revision still stale).
        rec = state.get_file_state("note", note.id)
        assert rec is not None
        assert rec.last_known_etag == "rev-stale"
        assert rec.dirty is True
    finally:
        state.close()


# ----------------------------------------------------- resolve: mine


def test_resolve_use_mine_force_overwrites_and_advances_etag(
    tmp_path: Path,
) -> None:
    _vault, note = _vault_with_note(tmp_path)
    state = SyncStateStore(tmp_path)
    try:
        conflict = ConflictReport(
            entity_type="note",
            entity_id=note.id,
            drive_file_id="FID-1",
            expected_revision="rev-stale",
            local_bytes=b"LOCAL",
            remote_bytes=b"REMOTE",
            remote_metadata=_drive_file(revision="rev-remote"),
        )
        with patch(
            "knowlet.core.sync.push.force_overwrite",
            return_value=_drive_file(revision="rev-mine-wins"),
        ) as fo:
            result = resolve_use_mine(service=object(), state=state, conflict=conflict)
        assert result.drive_file.head_revision_id == "rev-mine-wins"
        # force_overwrite was called with LOCAL bytes (the user
        # explicitly chose to clobber remote with their version).
        assert fo.call_args.kwargs["content"] == b"LOCAL"
        rec = state.get_file_state("note", note.id)
        assert rec is not None
        assert rec.last_known_etag == "rev-mine-wins"
        assert rec.dirty is False
    finally:
        state.close()


# ----------------------------------------------------- resolve: remote


def test_resolve_use_remote_overwrites_local_and_advances_etag(
    tmp_path: Path,
) -> None:
    _vault, note = _vault_with_note(tmp_path)
    state = SyncStateStore(tmp_path)
    try:
        conflict = ConflictReport(
            entity_type="note",
            entity_id=note.id,
            drive_file_id="FID-1",
            expected_revision="rev-stale",
            local_bytes=b"LOCAL",
            remote_bytes=b"REMOTE-WINS",
            remote_metadata=_drive_file(revision="rev-remote"),
        )
        assert note.path is not None
        resolve_use_remote(state=state, conflict=conflict, local_path=note.path)
        # Local file now has remote bytes.
        assert note.path.read_bytes() == b"REMOTE-WINS"
        # State advanced.
        rec = state.get_file_state("note", note.id)
        assert rec is not None
        assert rec.last_known_etag == "rev-remote"
        assert rec.dirty is False
    finally:
        state.close()


# ----------------------------------------------------- resolve: both


# ----------------------------------------------------- attachments (#121)


def _attachment_drive_file(*, name: str = "01HX.png") -> DriveFile:
    return DriveFile(
        id="FID-ATT-1",
        name=name,
        mime_type="image/png",
        modified_time="2026-05-11T12:00:00Z",
        head_revision_id="att-rev-1",
    )


def test_push_attachment_uploads_with_correct_mime_and_records(
    tmp_path: Path,
) -> None:
    att_path = tmp_path / "01HX.png"
    att_path.write_bytes(b"\x89PNG fake bytes")
    state = SyncStateStore(tmp_path)
    try:
        with (
            patch("knowlet.core.sync.push.find_appdata_files_by_name", return_value=[]),
            patch(
                "knowlet.core.sync.push.upload_new_file",
                return_value=_attachment_drive_file(),
            ) as up,
        ):
            result = push_attachment(
                service=object(),
                state=state,
                filename="01HX.png",
                path=att_path,
            )
        assert isinstance(result, PushResult)
        assert result.entity_type == ATTACHMENT_ENTITY_TYPE
        assert result.entity_id == "01HX.png"
        assert result.created is True
        kwargs = up.call_args.kwargs
        assert kwargs["name"] == drive_appdata_name(
            ATTACHMENT_ENTITY_TYPE,
            "01HX.png",
            vault_root=tmp_path,
        )
        assert kwargs["name"].endswith("__attachment__01HX.png")
        assert kwargs["content"] == b"\x89PNG fake bytes"
        assert kwargs["mime_type"] == "image/png"
        assert kwargs["parent_folder_id"] == "appDataFolder"
        rec = state.get_file_state(ATTACHMENT_ENTITY_TYPE, "01HX.png")
        assert rec is not None
        assert rec.drive_file_id == "FID-ATT-1"
        assert rec.dirty is False
    finally:
        state.close()


def test_push_attachment_is_idempotent_when_already_pushed(
    tmp_path: Path,
) -> None:
    att_path = tmp_path / "01HX.png"
    att_path.write_bytes(b"PNG")
    state = SyncStateStore(tmp_path)
    try:
        state.upsert_file_state(
            FileState(
                entity_type=ATTACHMENT_ENTITY_TYPE,
                entity_id="01HX.png",
                drive_file_id="FID-ATT-1",
                last_known_etag="att-rev-1",
                last_synced_at="2026-05-11T12:00:00Z",
                dirty=False,
            )
        )
        with patch(
            "knowlet.core.sync.push.upload_new_file",
        ) as up:
            result = push_attachment(
                service=object(),
                state=state,
                filename="01HX.png",
                path=att_path,
            )
        assert up.call_count == 0
        assert result.created is False
        assert result.drive_file.id == "FID-ATT-1"
    finally:
        state.close()


def test_push_attachment_raises_when_file_missing(tmp_path: Path) -> None:
    state = SyncStateStore(tmp_path)
    try:
        gone = tmp_path / "missing.png"
        try:
            push_attachment(
                service=object(),
                state=state,
                filename="missing.png",
                path=gone,
            )
        except AttachmentFileMissingError:
            pass
        else:
            raise AssertionError("expected AttachmentFileMissingError")
    finally:
        state.close()


def test_push_attachment_falls_back_to_octet_stream_for_unknown_ext(
    tmp_path: Path,
) -> None:
    """Drive doesn't strictly care about mime, but we should not crash
    on an unknown extension (e.g. ``.bin``)."""
    att_path = tmp_path / "01HX.weirdext"
    att_path.write_bytes(b"opaque")
    state = SyncStateStore(tmp_path)
    try:
        with (
            patch("knowlet.core.sync.push.find_appdata_files_by_name", return_value=[]),
            patch(
                "knowlet.core.sync.push.upload_new_file",
                return_value=_attachment_drive_file(name="01HX.weirdext"),
            ) as up,
        ):
            push_attachment(
                service=object(),
                state=state,
                filename="01HX.weirdext",
                path=att_path,
            )
        assert up.call_args.kwargs["mime_type"] == "application/octet-stream"
    finally:
        state.close()


# ----------------------------------------------------- synced JSON files


def test_push_digest_source_file_uploads_prefixed_name_and_records(
    tmp_path: Path,
) -> None:
    path = tmp_path / "01SRC-ai-feed.json"
    path.write_text('{"name":"AI feed"}\n', encoding="utf-8")
    state = SyncStateStore(tmp_path)
    try:
        with (
            patch("knowlet.core.sync.push.find_appdata_files_by_name", return_value=[]),
            patch(
                "knowlet.core.sync.push.upload_new_file",
                return_value=DriveFile(
                    id="FID-DIGEST-SOURCE",
                    name="digest-source__01SRC-ai-feed.json",
                    mime_type="application/json",
                    modified_time="2026-05-31T00:00:00Z",
                    head_revision_id="digest-rev-1",
                ),
            ) as up,
        ):
            result = push_vault_file(
                service=object(),
                state=state,
                entity_type=DIGEST_SOURCE_ENTITY_TYPE,
                entity_id=path.name,
                path=path,
            )
        assert result.entity_type == DIGEST_SOURCE_ENTITY_TYPE
        assert result.entity_id == path.name
        assert result.created is True
        kwargs = up.call_args.kwargs
        assert kwargs["name"] == drive_appdata_name(
            DIGEST_SOURCE_ENTITY_TYPE,
            "01SRC-ai-feed.json",
            vault_root=tmp_path,
        )
        assert kwargs["name"].endswith("__digest-source__01SRC-ai-feed.json")
        assert kwargs["content"] == b'{"name":"AI feed"}\n'
        assert kwargs["mime_type"] == "application/json"
        assert kwargs["parent_folder_id"] == "appDataFolder"
        rec = state.get_file_state(DIGEST_SOURCE_ENTITY_TYPE, path.name)
        assert rec is not None
        assert rec.drive_file_id == "FID-DIGEST-SOURCE"
        assert rec.last_known_etag == "digest-rev-1"
        assert rec.dirty is False
    finally:
        state.close()


def test_drive_appdata_name_rejects_unknown_json_entity() -> None:
    try:
        drive_appdata_name("unknown", "x.json")
    except ValueError as exc:
        assert "unsupported" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_push_syncable_vault_files_pushes_current_inventory(tmp_path: Path) -> None:
    vault = Vault(tmp_path)
    vault.init_layout()
    (vault.users_dir / "me.md").write_text("# Me\n", encoding="utf-8")
    (vault.cards_dir / "01CARD.json").write_text('{"front":"q"}\n', encoding="utf-8")
    state = SyncStateStore(vault.root)
    try:
        with (
            patch("knowlet.core.sync.push.find_appdata_files_by_name", return_value=[]),
            patch("knowlet.core.sync.push.upload_new_file") as upload,
        ):
            upload.side_effect = lambda *args, **kwargs: DriveFile(
                id=f"FID-{len(upload.call_args_list)}",
                name=kwargs["name"],
                mime_type=kwargs.get("mime_type") or "",
                modified_time="2026-06-04T00:00:00Z",
                head_revision_id=f"rev-{len(upload.call_args_list)}",
            )

            results = push_syncable_vault_files(
                service=object(),
                state=state,
                vault_root=vault.root,
            )

        pushed = {(result.entity_type, result.entity_id) for result in results}
        assert (USER_PROFILE_ENTITY_TYPE, "me.md") in pushed
        assert (CARD_ENTITY_TYPE, "01CARD.json") in pushed
        assert state.get_file_state(USER_PROFILE_ENTITY_TYPE, "me.md") is not None
        assert state.get_file_state(CARD_ENTITY_TYPE, "01CARD.json") is not None
    finally:
        state.close()


def test_resolve_keep_both_writes_sibling_and_keeps_local_dirty(
    tmp_path: Path,
) -> None:
    _vault, note = _vault_with_note(tmp_path)
    state = SyncStateStore(tmp_path)
    try:
        conflict = ConflictReport(
            entity_type="note",
            entity_id=note.id,
            drive_file_id="FID-1",
            expected_revision="rev-stale",
            local_bytes=b"LOCAL",
            remote_bytes=b"REMOTE-COPY",
            remote_metadata=_drive_file(revision="rev-remote"),
        )
        assert note.path is not None
        local_before = note.path.read_bytes()
        copy_path = resolve_keep_both(
            state=state,
            conflict=conflict,
            local_path=note.path,
            device_label="MacBook",
        )
        # Local untouched.
        assert note.path.read_bytes() == local_before
        # Copy holds remote bytes + sibling location.
        assert copy_path.exists()
        assert copy_path.read_bytes() == b"REMOTE-COPY"
        assert copy_path.parent == note.path.parent
        assert "conflict from MacBook" in copy_path.name
        # State: etag advanced to remote, but dirty=True so the next
        # push retries pushing local.
        rec = state.get_file_state("note", note.id)
        assert rec is not None
        assert rec.last_known_etag == "rev-remote"
        assert rec.dirty is True
    finally:
        state.close()
