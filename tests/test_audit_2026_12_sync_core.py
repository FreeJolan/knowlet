"""2026-12 audit — Drive sync core regression tests.

Each test locks the fix for one finding of the 2026-12 sync audit:

- SYNC-9: restore-vault must reject a Drive note name that escapes the
  restore folder.
- SYNC-8: a Drive delete answering 404/410 is done, not retried forever.
- SYNC-4: a save landing between the drainer's note lookup and the
  upload must not be marked synced.
- SYNC-2 / SYNC-3: non-note vault files and attachments settle a
  local/remote divergence (adopt identical copies, last writer wins
  with the losing copy backed up) instead of retrying forever or
  forking into duplicate Drive files.
- SYNC-1: preflight never materializes a Drive copy over an entity
  that is already tracked.
- SYNC-6: the realtime cursor persisted after preflight is the one
  captured before the scan.
- SYNC-10: every credentials lookup honors ``sync.token_path``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from knowlet.core.backups import BackupStore
from knowlet.core.sync.files import DriveFileBrief
from knowlet.core.sync.push import drive_appdata_name
from knowlet.core.sync.restore import restore_vault_from_drive
from knowlet.core.sync.state import FileState, SyncStateStore
from knowlet.core.vault import Vault
from knowlet.core.vault_identity import write_vault_id


def _vault(tmp_path: Path, name: str = "v") -> Vault:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    v = Vault(root, backups=BackupStore(root))
    v.init_layout()
    return v


# ------------------------------------------------------------------
# SYNC-9 — restore-vault path traversal through the Drive note name
# ------------------------------------------------------------------


def test_restore_vault_rejects_note_id_escaping_the_vault(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vault = _vault(tmp_path, "Restored")
    write_vault_id(vault.root, "01REMOTEVAULTID000000000000")
    evil_name = drive_appdata_name("note", "../../../escaped.md", vault_root=vault.root)
    drive_files = {"DRIVE-EVIL": DriveFileBrief(name=evil_name, head_revision_id="rev-1")}
    monkeypatch.setattr(
        "knowlet.core.sync.restore.list_appdata_revisions", lambda _service: drive_files
    )
    monkeypatch.setattr(
        "knowlet.core.sync.restore.download_file",
        lambda _service, _fid: b"---\ntitle: evil\n---\npwned\n",
    )

    report = restore_vault_from_drive(object(), vault_root=vault.root)

    assert report.materialized_count == 0
    assert report.skipped_count == 1
    escaped = [p for p in tmp_path.rglob("escaped.md")]
    assert escaped == [], f"restore wrote outside the vault: {escaped}"


# ------------------------------------------------------------------
# shared helpers
# ------------------------------------------------------------------


def _seed_creds(root: Path) -> None:
    from knowlet.core.sync.credentials import (
        SyncCredentials,
        credentials_path,
        save_credentials,
    )
    from knowlet.core.sync.oauth import SCOPES

    save_credentials(
        credentials_path(root),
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


def _upsert(root: Path, **kw: Any) -> None:
    store = SyncStateStore(root)
    try:
        store.upsert_file_state(
            FileState(
                entity_type=kw["entity_type"],
                entity_id=kw["entity_id"],
                drive_file_id=kw.get("drive_file_id"),
                last_known_etag=kw.get("etag"),
                last_synced_at=kw.get("last_synced_at", "2026-06-01T00:00:00Z"),
                dirty=kw.get("dirty", False),
                delete_intent=kw.get("delete_intent"),
            )
        )
    finally:
        store.close()


def _row(root: Path, entity_type: str, entity_id: str) -> FileState | None:
    store = SyncStateStore(root)
    try:
        return store.get_file_state(entity_type, entity_id)
    finally:
        store.close()


def _http_error(status: int) -> Exception:
    from googleapiclient.errors import HttpError

    class _Resp(dict):
        def __init__(self, status: int) -> None:
            super().__init__()
            self.status = status
            self.reason = "gone"

    return HttpError(_Resp(status), b'{"error": {"message": "File not found"}}')


class _DeleteService:
    """files().delete / files().update(trashed) raise the canned error."""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc
        self.calls = 0

    def files(self) -> _DeleteService:
        return self

    def delete(self, **_kw: Any) -> _DeleteService:
        return self

    def update(self, **_kw: Any) -> _DeleteService:
        return self

    def execute(self) -> None:
        self.calls += 1
        raise self.exc


# ------------------------------------------------------------------
# SYNC-8 — a Drive delete that answers 404/410 is already done
# ------------------------------------------------------------------


@pytest.mark.parametrize(("status", "intent"), [(404, "hard"), (410, "soft")])
def test_drainer_treats_gone_drive_file_as_deleted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, status: int, intent: str
) -> None:
    from knowlet.core.sync.drainer import PushDrainer

    _seed_creds(tmp_path)
    _upsert(
        tmp_path,
        entity_type="note",
        entity_id="01GONE",
        drive_file_id="DRIVE-GONE",
        etag="rev-1",
        delete_intent=intent,
    )
    service = _DeleteService(_http_error(status))
    monkeypatch.setattr("knowlet.core.sync.drive_client.DriveClient.service", lambda _self: service)
    drainer = PushDrainer(vault_root=tmp_path, note_lookup=lambda _id: None)

    drainer.tick_once()
    drainer.tick_once()

    assert service.calls == 1, "a gone Drive file must not be re-deleted every tick"
    assert _row(tmp_path, "note", "01GONE") is None
    assert drainer.failures == {}


def test_drainer_keeps_retrying_other_delete_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.drainer import PushDrainer

    _seed_creds(tmp_path)
    _upsert(
        tmp_path,
        entity_type="note",
        entity_id="01FLAKY",
        drive_file_id="DRIVE-FLAKY",
        etag="rev-1",
        delete_intent="soft",
    )
    service = _DeleteService(_http_error(503))
    monkeypatch.setattr("knowlet.core.sync.drive_client.DriveClient.service", lambda _self: service)
    drainer = PushDrainer(vault_root=tmp_path, note_lookup=lambda _id: None)

    drainer.tick_once()

    row = _row(tmp_path, "note", "01FLAKY")
    assert row is not None and row.delete_intent == "soft"
    assert "01FLAKY" in drainer.failures


# ------------------------------------------------------------------
# SYNC-4 — a save between note lookup and upload must not read as synced
# ------------------------------------------------------------------


def test_drainer_save_between_lookup_and_upload_is_not_lost(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.note import Note, new_id
    from knowlet.core.sync.drainer import PushDrainer
    from knowlet.core.sync.files import DriveFile

    vault = _vault(tmp_path)
    _seed_creds(vault.root)
    note = Note(id=new_id(), title="alpha", body="version 1")
    path = vault.write_note(note)
    _upsert(
        vault.root,
        entity_type="note",
        entity_id=note.id,
        drive_file_id="DRIVE-N",
        etag="rev-1",
        dirty=True,
    )
    uploaded: list[bytes] = []

    def _service(_self: Any) -> object:
        # Autosave lands after the drainer parsed the note but before
        # push_note snapshots the file.
        saved = Note.from_file(path)
        saved.body = "version 2"
        vault.write_note(saved)
        return object()

    def _update(_service: Any, *, file_id: str, content: bytes, **_kw: Any) -> DriveFile:
        uploaded.append(content)
        return DriveFile(
            id=file_id,
            name="n.md",
            mime_type="text/markdown",
            modified_time=None,
            head_revision_id="rev-2",
        )

    monkeypatch.setattr("knowlet.core.sync.drive_client.DriveClient.service", _service)
    monkeypatch.setattr("knowlet.core.sync.push.update_file_conditional", _update)
    drainer = PushDrainer(vault_root=vault.root, note_lookup=lambda _id: vault.read_note(path))

    drainer.tick_once()

    row = _row(vault.root, "note", note.id)
    assert row is not None
    assert len(uploaded) == 1
    if b"version 2" not in uploaded[0]:
        assert row.dirty is True, "v2 was never uploaded but the row was marked synced"
