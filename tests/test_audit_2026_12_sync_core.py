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

import os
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


# ------------------------------------------------------------------
# in-memory Drive for the push module
# ------------------------------------------------------------------


class _PushDrive:
    """Fake appData behind the Drive helpers ``push.py`` imports.

    ``files``: ``file_id -> [name, bytes, head_revision, modified_time]``."""

    def __init__(self) -> None:
        self.files: dict[str, list[Any]] = {}
        self.uploads: list[str] = []
        self.updates: list[str] = []
        self._n = 0

    def put(self, file_id: str, name: str, body: bytes, rev: str, modified: str) -> None:
        self.files[file_id] = [name, body, rev, modified]

    def meta(self, file_id: str) -> Any:
        from knowlet.core.sync.files import DriveFile

        name, _body, rev, modified = self.files[file_id]
        return DriveFile(
            id=file_id, name=name, mime_type="", modified_time=modified, head_revision_id=rev
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from knowlet.core.sync.files import RemoteVersionMismatchError

        def _upload(_s: Any, *, name: str, content: bytes, **_kw: Any) -> Any:
            self._n += 1
            fid = f"DRIVE-NEW-{self._n}"
            self.put(fid, name, content, f"rev-up-{self._n}", "2026-12-01T00:00:00.000Z")
            self.uploads.append(fid)
            return self.meta(fid)

        def _update(
            _s: Any, *, file_id: str, content: bytes, expected_revision: str, **_kw: Any
        ) -> Any:
            rev = self.files[file_id][2]
            if rev != expected_revision:
                raise RemoteVersionMismatchError(
                    file_id=file_id, expected_revision=expected_revision, actual_revision=rev
                )
            self._n += 1
            self.files[file_id][1] = content
            self.files[file_id][2] = f"rev-up-{self._n}"
            self.updates.append(file_id)
            return self.meta(file_id)

        def _by_name(_s: Any, name: str) -> list[Any]:
            return [self.meta(fid) for fid, f in self.files.items() if f[0] == name]

        monkeypatch.setattr("knowlet.core.sync.push.upload_new_file", _upload)
        monkeypatch.setattr("knowlet.core.sync.push.update_file_conditional", _update)
        monkeypatch.setattr(
            "knowlet.core.sync.push.get_file_metadata", lambda _s, fid: self.meta(fid)
        )
        monkeypatch.setattr(
            "knowlet.core.sync.push.download_file", lambda _s, fid: self.files[fid][1]
        )
        monkeypatch.setattr("knowlet.core.sync.push.find_appdata_files_by_name", _by_name)


def _card(vault: Vault, body: str, *, mtime: float | None = None) -> Path:
    path = vault.cards_dir / "01CARD.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _backups(vault: Vault, entity_type: str, entity_id: str) -> list[bytes]:
    return [
        e.path.read_bytes()
        for e in BackupStore(vault.root).list_backups(entity_type=entity_type, entity_id=entity_id)
    ]


# ------------------------------------------------------------------
# SYNC-2 — a vault-file divergence settles instead of retrying forever
# ------------------------------------------------------------------


def test_vault_file_divergence_local_newer_wins_and_backs_up_remote(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.push import push_vault_file
    from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE

    vault = _vault(tmp_path)
    drive = _PushDrive()
    drive.install(monkeypatch)
    name = drive_appdata_name(CARD_ENTITY_TYPE, "01CARD.json", vault_root=vault.root)
    # Device A reviewed the card first (rev-2); this device reviewed it later.
    drive.put("DRIVE-CARD", name, b'{"reviewed_on": "A"}', "rev-2", "2020-01-01T00:00:00.000Z")
    path = _card(vault, '{"reviewed_on": "B"}')
    _upsert(
        vault.root,
        entity_type=CARD_ENTITY_TYPE,
        entity_id="01CARD.json",
        drive_file_id="DRIVE-CARD",
        etag="rev-1",
        dirty=True,
    )
    store = SyncStateStore(vault.root)
    try:
        result = push_vault_file(
            service=object(),
            state=store,
            entity_type=CARD_ENTITY_TYPE,
            entity_id="01CARD.json",
            path=path,
        )
    finally:
        store.close()

    assert result.pulled_remote is False
    assert drive.files["DRIVE-CARD"][1] == b'{"reviewed_on": "B"}'
    assert _backups(vault, CARD_ENTITY_TYPE, "01CARD.json") == [b'{"reviewed_on": "A"}']
    row = _row(vault.root, CARD_ENTITY_TYPE, "01CARD.json")
    assert row is not None and row.dirty is False
    assert row.last_known_etag == drive.files["DRIVE-CARD"][2]


def test_vault_file_divergence_remote_newer_wins_and_backs_up_local(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.push import push_vault_file
    from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE

    vault = _vault(tmp_path)
    drive = _PushDrive()
    drive.install(monkeypatch)
    name = drive_appdata_name(CARD_ENTITY_TYPE, "01CARD.json", vault_root=vault.root)
    drive.put("DRIVE-CARD", name, b'{"reviewed_on": "A"}', "rev-2", "2030-01-01T00:00:00.000Z")
    path = _card(vault, '{"reviewed_on": "B"}', mtime=1_600_000_000)
    _upsert(
        vault.root,
        entity_type=CARD_ENTITY_TYPE,
        entity_id="01CARD.json",
        drive_file_id="DRIVE-CARD",
        etag="rev-1",
        dirty=True,
    )
    store = SyncStateStore(vault.root)
    try:
        result = push_vault_file(
            service=object(),
            state=store,
            entity_type=CARD_ENTITY_TYPE,
            entity_id="01CARD.json",
            path=path,
        )
    finally:
        store.close()

    assert result.pulled_remote is True
    assert path.read_bytes() == b'{"reviewed_on": "A"}'
    assert drive.updates == []
    assert _backups(vault, CARD_ENTITY_TYPE, "01CARD.json") == [b'{"reviewed_on": "B"}']
    row = _row(vault.root, CARD_ENTITY_TYPE, "01CARD.json")
    assert row is not None and row.dirty is False and row.last_known_etag == "rev-2"


def test_drainer_settles_vault_file_divergence_without_retrying(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.drainer import PushDrainer
    from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE

    vault = _vault(tmp_path)
    _seed_creds(vault.root)
    drive = _PushDrive()
    drive.install(monkeypatch)
    monkeypatch.setattr(
        "knowlet.core.sync.drive_client.DriveClient.service", lambda _self: object()
    )
    name = drive_appdata_name(CARD_ENTITY_TYPE, "01CARD.json", vault_root=vault.root)
    drive.put("DRIVE-CARD", name, b'{"reviewed_on": "A"}', "rev-2", "2030-01-01T00:00:00.000Z")
    path = _card(vault, '{"reviewed_on": "B"}', mtime=1_600_000_000)
    _upsert(
        vault.root,
        entity_type=CARD_ENTITY_TYPE,
        entity_id="01CARD.json",
        drive_file_id="DRIVE-CARD",
        etag="rev-1",
        dirty=True,
    )
    pulled: list[tuple[str, str]] = []
    drainer = PushDrainer(
        vault_root=vault.root,
        note_lookup=lambda _id: None,
        synced_file_lookup=lambda _t, _i: path,
        on_file_pulled=lambda t, i, _p: pulled.append((t, i)),
    )

    drainer.tick_once()

    assert drainer.failures == {}
    assert pulled == [(CARD_ENTITY_TYPE, "01CARD.json")]
    row = _row(vault.root, CARD_ENTITY_TYPE, "01CARD.json")
    assert row is not None and row.dirty is False


# ------------------------------------------------------------------
# SYNC-3 — first push reuses a same-name Drive copy instead of forking
# ------------------------------------------------------------------


def test_first_push_vault_file_adopts_identical_same_name_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.push import push_vault_file
    from knowlet.core.sync.tracked_files import FAVORITES_ENTITY_TYPE

    vault = _vault(tmp_path)
    drive = _PushDrive()
    drive.install(monkeypatch)
    path = vault.state_dir / "favorites.json"
    path.write_text('{"ids": ["n1"]}', encoding="utf-8")
    name = drive_appdata_name(FAVORITES_ENTITY_TYPE, "favorites.json", vault_root=vault.root)
    drive.put("DRIVE-FAV", name, b'{"ids": ["n1"]}', "rev-7", "2026-01-01T00:00:00.000Z")
    store = SyncStateStore(vault.root)
    try:
        push_vault_file(
            service=object(),
            state=store,
            entity_type=FAVORITES_ENTITY_TYPE,
            entity_id="favorites.json",
            path=path,
        )
    finally:
        store.close()

    assert drive.uploads == [], "a same-name copy already exists; uploading forks it"
    row = _row(vault.root, FAVORITES_ENTITY_TYPE, "favorites.json")
    assert row is not None
    assert (row.drive_file_id, row.last_known_etag, row.dirty) == ("DRIVE-FAV", "rev-7", False)


def test_first_push_vault_file_settles_divergent_same_name_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.push import push_vault_file
    from knowlet.core.sync.tracked_files import FAVORITES_ENTITY_TYPE

    vault = _vault(tmp_path)
    drive = _PushDrive()
    drive.install(monkeypatch)
    path = vault.state_dir / "favorites.json"
    path.write_text('{"ids": ["mine"]}', encoding="utf-8")
    name = drive_appdata_name(FAVORITES_ENTITY_TYPE, "favorites.json", vault_root=vault.root)
    drive.put("DRIVE-FAV", name, b'{"ids": ["theirs"]}', "rev-7", "2020-01-01T00:00:00.000Z")
    store = SyncStateStore(vault.root)
    try:
        push_vault_file(
            service=object(),
            state=store,
            entity_type=FAVORITES_ENTITY_TYPE,
            entity_id="favorites.json",
            path=path,
        )
    finally:
        store.close()

    assert drive.uploads == []
    assert list(drive.files) == ["DRIVE-FAV"]
    assert drive.files["DRIVE-FAV"][1] == b'{"ids": ["mine"]}'
    assert _backups(vault, FAVORITES_ENTITY_TYPE, "favorites.json") == [b'{"ids": ["theirs"]}']
    row = _row(vault.root, FAVORITES_ENTITY_TYPE, "favorites.json")
    assert row is not None and row.drive_file_id == "DRIVE-FAV" and row.dirty is False


def test_first_push_attachment_adopts_existing_same_name_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.push import ATTACHMENT_ENTITY_TYPE, push_attachment

    vault = _vault(tmp_path)
    drive = _PushDrive()
    drive.install(monkeypatch)
    vault.attachments_dir.mkdir(parents=True, exist_ok=True)
    path = vault.attachments_dir / "01ATT.png"
    path.write_bytes(b"\x89PNG-bytes")
    name = drive_appdata_name(ATTACHMENT_ENTITY_TYPE, "01ATT.png", vault_root=vault.root)
    drive.put("DRIVE-ATT", name, b"\x89PNG-bytes", "rev-a", "2026-01-01T00:00:00.000Z")
    store = SyncStateStore(vault.root)
    try:
        push_attachment(service=object(), state=store, filename="01ATT.png", path=path)
    finally:
        store.close()

    assert drive.uploads == []
    row = _row(vault.root, ATTACHMENT_ENTITY_TYPE, "01ATT.png")
    assert row is not None and row.drive_file_id == "DRIVE-ATT" and row.dirty is False


# ------------------------------------------------------------------
# SYNC-1 — preflight must not materialize over tracked / edited entities
# ------------------------------------------------------------------


class _ListingService:
    def __init__(self, files: list[dict[str, str]]) -> None:
        self._files = files

    def files(self) -> _ListingService:
        return self

    def list(self, **_kw: Any) -> _ListingService:
        return self

    def execute(self) -> dict[str, Any]:
        return {"files": self._files}


def _scan(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    files: list[dict[str, str]],
    state: SyncStateStore,
    materialized: list[str],
) -> Any:
    from knowlet.core.sync.preflight import preflight_scan

    monkeypatch.setattr(
        "knowlet.core.sync.preflight._maybe_heartbeat_pass",
        lambda **_kw: _ListingService(files),
    )
    return preflight_scan(
        vault_root=root,
        state_store=state,
        note_meta_lookup=lambda _id: None,
        note_path_lookup=lambda _id: None,
        auto_pull_service_factory=lambda: object(),
        materialize_drive_file=lambda fid, _brief: materialized.append(fid) or fid,
        delete_local_vault_file_for_drive_deleted=lambda _t, _i: None,
    )


def test_preflight_pass_b_skips_copies_of_any_tracked_entity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.push import ATTACHMENT_ENTITY_TYPE
    from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE, FAVORITES_ENTITY_TYPE

    _seed_creds(tmp_path)
    _upsert(
        tmp_path,
        entity_type=CARD_ENTITY_TYPE,
        entity_id="01CARD.json",
        drive_file_id="DRIVE-CARD-A",
        etag="rev-1",
    )
    _upsert(tmp_path, entity_type=FAVORITES_ENTITY_TYPE, entity_id="favorites.json", dirty=True)
    _upsert(
        tmp_path,
        entity_type=ATTACHMENT_ENTITY_TYPE,
        entity_id="01ATT.png",
        drive_file_id="DRIVE-ATT-A",
        etag="rev-1",
    )

    def entry(fid: str, entity_type: str, entity_id: str, rev: str = "rev-1") -> dict[str, str]:
        return {
            "id": fid,
            "name": drive_appdata_name(entity_type, entity_id, vault_root=tmp_path),
            "headRevisionId": rev,
        }

    files = [
        entry("DRIVE-CARD-A", CARD_ENTITY_TYPE, "01CARD.json"),
        entry("DRIVE-CARD-B", CARD_ENTITY_TYPE, "01CARD.json"),
        entry("DRIVE-FAV", FAVORITES_ENTITY_TYPE, "favorites.json"),
        entry("DRIVE-ATT-A", ATTACHMENT_ENTITY_TYPE, "01ATT.png"),
        entry("DRIVE-ATT-B", ATTACHMENT_ENTITY_TYPE, "01ATT.png"),
        entry("DRIVE-NEW-CARD", CARD_ENTITY_TYPE, "01NEW.json"),
    ]
    materialized: list[str] = []
    state = SyncStateStore(tmp_path)
    try:
        report = _scan(monkeypatch, tmp_path, files, state, materialized)
    finally:
        state.close()

    assert materialized == ["DRIVE-NEW-CARD"]
    assert report.cloned_from_drive_ids == ["DRIVE-NEW-CARD"]


def test_preflight_vault_file_pass_rechecks_row_before_pulling(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The scan lists rows once; a save made while it runs flips the row
    dirty. The pull must look at the row as it is now."""
    from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE

    _seed_creds(tmp_path)
    _upsert(
        tmp_path,
        entity_type=CARD_ENTITY_TYPE,
        entity_id="01CARD.json",
        drive_file_id="DRIVE-CARD",
        etag="rev-1",
    )
    files = [
        {
            "id": "DRIVE-CARD",
            "name": drive_appdata_name(CARD_ENTITY_TYPE, "01CARD.json", vault_root=tmp_path),
            "headRevisionId": "rev-2",
        }
    ]
    state = SyncStateStore(tmp_path)
    snapshot = state.list_all_files()
    # The card is edited after the scan took its row snapshot.
    _upsert(
        tmp_path,
        entity_type=CARD_ENTITY_TYPE,
        entity_id="01CARD.json",
        drive_file_id="DRIVE-CARD",
        etag="rev-1",
        dirty=True,
    )
    monkeypatch.setattr(state, "list_all_files", lambda: snapshot)
    materialized: list[str] = []
    try:
        _scan(monkeypatch, tmp_path, files, state, materialized)
    finally:
        state.close()

    assert materialized == [], "a row that turned dirty mid-scan must not be pulled over"
