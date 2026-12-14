"""2026-12 audit — `knowlet sync push` and snapshot / backup restores.

- SYNC-2: one failing file must not crash `knowlet sync push` with a
  traceback; the rest still push and the failure is reported.
- SYNC-7: `knowlet sync push` only pushes notes with local changes;
  notes that are merely behind Drive are not reported as conflicts.
- CLI-3: restoring a snapshot / a backup must not be silently reverted
  by sync.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from knowlet.cli.main import app
from knowlet.config import KnowletConfig, save_config
from knowlet.core.backups import BackupStore
from knowlet.core.sync.credentials import SyncCredentials, credentials_path, save_credentials
from knowlet.core.sync.files import DriveFile
from knowlet.core.sync.oauth import SCOPES
from knowlet.core.sync.push import PushResult
from knowlet.core.sync.state import FileState, SyncStateStore
from knowlet.core.vault import Vault

runner = CliRunner()


def _vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, connect: bool = True) -> Vault:
    vault = Vault(tmp_path, backups=BackupStore(tmp_path))
    vault.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    save_config(vault.root, cfg, sync_snapshot=False)
    monkeypatch.setenv("KNOWLET_VAULT", str(vault.root))
    if connect:
        save_credentials(
            credentials_path(vault.root),
            SyncCredentials(
                user_email="alice@example.com",
                token={
                    "scopes": list(SCOPES),
                    "token": "x",
                    "refresh_token": "y",
                    "client_id": "c",
                    "client_secret": "s",
                    "token_uri": "https://oauth2.googleapis.com/token",
                },
            ),
        )
        monkeypatch.setattr(
            "knowlet.core.sync.drive_client.DriveClient.service", lambda _self: object()
        )
    return vault


def _track(vault: Vault, entity_type: str, entity_id: str, **kw: Any) -> None:
    store = SyncStateStore(vault.root)
    try:
        store.upsert_file_state(
            FileState(
                entity_type=entity_type,
                entity_id=entity_id,
                drive_file_id=kw.get("drive_file_id"),
                last_known_etag=kw.get("etag"),
                last_synced_at=kw.get("last_synced_at", "2099-01-01T00:00:00Z"),
                dirty=kw.get("dirty", False),
            )
        )
    finally:
        store.close()


def _row(vault: Vault, entity_type: str, entity_id: str) -> FileState | None:
    store = SyncStateStore(vault.root)
    try:
        return store.get_file_state(entity_type, entity_id)
    finally:
        store.close()


def _drive_file(file_id: str, rev: str) -> DriveFile:
    return DriveFile(id=file_id, name="x", mime_type="", modified_time=None, head_revision_id=rev)


# ------------------------------------------------------------------
# SYNC-2 — per-file failures in `knowlet sync push`
# ------------------------------------------------------------------


def test_sync_push_reports_a_failing_vault_file_and_keeps_going(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.files import RemoteVersionMismatchError

    vault = _vault(tmp_path, monkeypatch)
    (vault.cards_dir / "01BAD.json").write_text('{"front": "bad"}', encoding="utf-8")
    (vault.cards_dir / "01OK.json").write_text('{"front": "ok"}', encoding="utf-8")
    pushed: list[str] = []

    def _push_vault_file(*, entity_type: str, entity_id: str, **_kw: Any) -> PushResult:
        if entity_id == "01BAD.json":
            raise RemoteVersionMismatchError(
                file_id="DRIVE-BAD", expected_revision="rev-1", actual_revision="rev-2"
            )
        pushed.append(entity_id)
        return PushResult(
            entity_type=entity_type,
            entity_id=entity_id,
            drive_file=_drive_file("DRIVE-OK", "rev-1"),
            created=True,
        )

    monkeypatch.setattr("knowlet.core.sync.push.push_vault_file", _push_vault_file)

    result = runner.invoke(app, ["sync", "push"])

    assert not isinstance(result.exception, RemoteVersionMismatchError), result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 1
    assert "01OK.json" in pushed, "files after the failing one must still be pushed"
    assert "01BAD.json" in result.output


# ------------------------------------------------------------------
# SYNC-7 — `knowlet sync push` only pushes what changed locally
# ------------------------------------------------------------------


def test_sync_push_only_pushes_notes_and_files_with_local_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.note import Note, new_id
    from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE

    vault = _vault(tmp_path, monkeypatch)
    synced = Note(id=new_id(), title="Synced", body="unchanged")
    edited = Note(id=new_id(), title="Edited", body="local edit")
    fresh = Note(id=new_id(), title="Fresh", body="never pushed")
    for n in (synced, edited, fresh):
        vault.write_note(n)
    # last_synced_at in the future: the files are not newer than the sync.
    _track(vault, "note", synced.id, drive_file_id="DRIVE-S", etag="rev-1")
    _track(vault, "note", edited.id, drive_file_id="DRIVE-E", etag="rev-1", dirty=True)
    (vault.cards_dir / "01CARD.json").write_text('{"front": "q"}', encoding="utf-8")
    _track(vault, CARD_ENTITY_TYPE, "01CARD.json", drive_file_id="DRIVE-C", etag="rev-1")
    pushed_notes: list[str] = []
    pushed_files: list[str] = []

    def _push_note(*, note: Any, **_kw: Any) -> PushResult:
        pushed_notes.append(note.id)
        return PushResult(
            entity_type="note",
            entity_id=note.id,
            drive_file=_drive_file("DRIVE-X", "rev-2"),
            created=False,
        )

    def _push_vault_file(*, entity_type: str, entity_id: str, **_kw: Any) -> PushResult:
        pushed_files.append(entity_id)
        return PushResult(
            entity_type=entity_type,
            entity_id=entity_id,
            drive_file=_drive_file("DRIVE-Y", "rev-2"),
            created=False,
        )

    monkeypatch.setattr("knowlet.core.sync.push.push_note", _push_note)
    monkeypatch.setattr("knowlet.core.sync.push.push_vault_file", _push_vault_file)

    result = runner.invoke(app, ["sync", "push"])

    assert result.exit_code == 0, result.output
    assert sorted(pushed_notes) == sorted([edited.id, fresh.id])
    assert "01CARD.json" not in pushed_files
    assert "Conflict" not in result.output


# ------------------------------------------------------------------
# CLI-3 — sync must not silently revert a snapshot / backup restore
# ------------------------------------------------------------------


def test_restore_snapshot_keeps_live_sync_state_and_queues_restored_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.note import Note, new_id
    from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE

    vault = _vault(tmp_path, monkeypatch)
    note = Note(id=new_id(), title="Plan", body="version 1")
    vault.write_note(note)
    card = vault.cards_dir / "01CARD.json"
    card.write_text('{"front": "v1"}', encoding="utf-8")
    _track(vault, "note", note.id, drive_file_id="DRIVE-N", etag="rev-1")
    _track(vault, CARD_ENTITY_TYPE, "01CARD.json", drive_file_id="DRIVE-C", etag="rev-1")
    r = runner.invoke(app, ["vault", "snapshot", "--label", "before"])
    assert r.exit_code == 0, r.output

    # Later: both were edited and synced (Drive is now at rev-2).
    edited = Note.from_file(vault.notes_dir / f"{note.id}.md")
    edited.body = "version 2"
    vault.write_note(edited)
    card.write_text('{"front": "v2"}', encoding="utf-8")
    _track(vault, "note", note.id, drive_file_id="DRIVE-N", etag="rev-2")
    _track(vault, CARD_ENTITY_TYPE, "01CARD.json", drive_file_id="DRIVE-C", etag="rev-2")

    r = runner.invoke(app, ["vault", "restore-snapshot", "-y", "2"])
    assert r.exit_code == 0, r.output

    assert "version 1" in (vault.notes_dir / f"{note.id}.md").read_text(encoding="utf-8")
    note_row = _row(vault, "note", note.id)
    card_row = _row(vault, CARD_ENTITY_TYPE, "01CARD.json")
    assert note_row is not None and card_row is not None
    # The live sync state (Drive is at rev-2) survives the restore...
    assert note_row.last_known_etag == "rev-2"
    assert card_row.last_known_etag == "rev-2"
    # ...and the restored content is queued to be pushed, not "stale".
    assert note_row.dirty is True
    assert card_row.dirty is True


def test_backups_restore_queues_the_restored_note_for_push(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.note import Note, new_id

    vault = _vault(tmp_path, monkeypatch)
    note = Note(id=new_id(), title="Plan", body="old version")
    path = vault.write_note(note)
    backup = BackupStore(vault.root).backup_before_overwrite("note", note.id, path)
    assert backup is not None
    _track(vault, "note", note.id, drive_file_id="DRIVE-N", etag="rev-2")
    # The user moves the live file aside, then restores the backup.
    path.rename(tmp_path / "aside.md")

    r = runner.invoke(app, ["backups", "restore", str(backup), "--to", str(path)])
    assert r.exit_code == 0, r.output

    assert "old version" in path.read_text(encoding="utf-8")
    row = _row(vault, "note", note.id)
    assert row is not None and row.dirty is True
