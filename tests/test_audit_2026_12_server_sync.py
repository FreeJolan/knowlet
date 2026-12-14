"""2026-12 audit — web server Drive-sync wiring regression tests.

- SYNC-10: a custom ``sync.token_path`` is honored by every sync route.
- WEB-1: pulling the settings snapshot keeps long-lived config holders
  (LLM client) pointed at the live config sections.
- SYNC-1: materializing a Drive file never silently replaces an
  untracked / dirty local copy.
- SYNC-5: resolve-merge is conditional on the revision the merge was
  built from, and bumps the note's ``updated_at``.
- SYNC-6: the realtime cursor stored after preflight is the one
  captured before the scan.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from knowlet.config import KnowletConfig, save_config
from knowlet.core.audit_log import AuditEventStore
from knowlet.core.backups import BackupStore
from knowlet.core.sync.credentials import SyncCredentials, credentials_path, save_credentials
from knowlet.core.sync.files import DriveFileBrief
from knowlet.core.sync.oauth import SCOPES
from knowlet.core.sync.push import drive_appdata_name
from knowlet.core.sync.state import FileState, SyncStateStore
from knowlet.core.vault import Vault
from knowlet.web.server import create_app


def _creds() -> SyncCredentials:
    return SyncCredentials(
        user_email="alice@example.com",
        token={
            "scopes": list(SCOPES),
            "token": "x",
            "refresh_token": "y",
            "client_id": "c",
            "client_secret": "s",
            "token_uri": "https://oauth2.googleapis.com/token",
        },
    )


def _app(tmp_path: Path, *, cfg: KnowletConfig | None = None, init: bool = True):
    v = Vault(tmp_path, audit_log=AuditEventStore(tmp_path), backups=BackupStore(tmp_path))
    v.init_layout()
    cfg = cfg or KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    cfg.llm.api_key = "stub"
    save_config(v.root, cfg)
    app = create_app(v, cfg)
    if init:
        app.state.web_state.runtime_or_init()
    return app, TestClient(app), v


class _FakeDrive:
    """In-memory appData: ``file_id -> (name, bytes, head_revision)``.

    Patches the Drive seams the preflight endpoint and the
    materialize callback reach for, so no request leaves the process."""

    def __init__(self) -> None:
        self.files: dict[str, tuple[str, bytes, str]] = {}
        # Drive's change-log position; getStartPageToken returns "now".
        self.clock = 0
        self.start_tokens: list[str] = []
        # Simulates another device writing right after the appData
        # listing was taken.
        self.change_after_listing = False

    def put(self, file_id: str, name: str, body: bytes, rev: str) -> None:
        self.files[file_id] = (name, body, rev)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "knowlet.core.sync.drive_client.DriveClient.service", lambda _self: object()
        )
        monkeypatch.setattr(
            "knowlet.core.sync.preflight._maybe_heartbeat_pass", lambda **_kw: object()
        )

        def _list(_service: Any) -> dict[str, DriveFileBrief]:
            listing = {
                fid: DriveFileBrief(head_revision_id=rev, name=name)
                for fid, (name, _body, rev) in self.files.items()
            }
            if self.change_after_listing:
                self.clock += 1
            return listing

        monkeypatch.setattr("knowlet.core.sync.files.list_appdata_revisions", _list)
        monkeypatch.setattr(
            "knowlet.core.sync.files.download_file", lambda _service, fid: self.files[fid][1]
        )

        def _token(_client: Any) -> str:
            token = f"tok-{self.clock}"
            self.start_tokens.append(token)
            return token

        monkeypatch.setattr("knowlet.core.sync.freshness.get_initial_start_page_token", _token)


def _connect(v: Vault) -> None:
    save_credentials(credentials_path(v.root), _creds())


def _track(v: Vault, entity_type: str, entity_id: str, **kw: Any) -> None:
    store = SyncStateStore(v.root)
    try:
        store.upsert_file_state(
            FileState(
                entity_type=entity_type,
                entity_id=entity_id,
                drive_file_id=kw.get("drive_file_id"),
                last_known_etag=kw.get("etag"),
                last_synced_at=kw.get("last_synced_at", "2020-01-01T00:00:00Z"),
                dirty=kw.get("dirty", False),
            )
        )
    finally:
        store.close()


def _row(v: Vault, entity_type: str, entity_id: str) -> FileState | None:
    store = SyncStateStore(v.root)
    try:
        return store.get_file_state(entity_type, entity_id)
    finally:
        store.close()


# ------------------------------------------------------------------
# SYNC-10 — one credentials location for every caller
# ------------------------------------------------------------------


def test_custom_token_path_is_used_by_auth_status_drainer_and_disconnect(
    tmp_path: Path,
) -> None:
    from knowlet.core.sync.credentials import credentials_path
    from knowlet.core.sync.status import sync_auth_status

    cfg = KnowletConfig()
    cfg.sync.token_path = "private/tokens.json"
    _app_obj, client, v = _app(tmp_path, cfg=cfg)
    custom = v.root / "private" / "tokens.json"
    save_credentials(custom, _creds())

    assert credentials_path(v.root) == custom
    # The drainer / preflight / status path only gets the vault root.
    assert sync_auth_status(v.root) is None
    body = client.get("/api/sync/auth-status").json()
    assert body["connected"] is True, body

    r = client.post("/api/sync/disconnect")
    assert r.status_code == 200
    assert r.json()["removed_token_file"] is True
    assert not custom.exists()
    assert client.get("/api/sync/auth-status").json()["connected"] is False


# ------------------------------------------------------------------
# WEB-1 — a pulled settings snapshot must not orphan the LLM client
# ------------------------------------------------------------------


def test_pulled_config_snapshot_keeps_runtime_llm_client_live(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.tracked_files import CONFIG_SNAPSHOT_ENTITY_TYPE

    app, client, v = _app(tmp_path)
    _connect(v)
    drive = _FakeDrive()
    drive.install(monkeypatch)
    snapshot_id = "config-public.toml"
    drive.put(
        "DRIVE-CFG",
        drive_appdata_name(CONFIG_SNAPSHOT_ENTITY_TYPE, snapshot_id, vault_root=v.root),
        b'[llm]\nbase_url = "https://remote.example.test/v1"\nmodel = "remote-model"\n',
        "rev-2",
    )
    _track(v, CONFIG_SNAPSHOT_ENTITY_TYPE, snapshot_id, drive_file_id="DRIVE-CFG", etag="rev-1")
    runtime = app.state.web_state.runtime

    assert client.post("/api/sync/preflight").status_code == 200

    assert runtime.llm.cfg.base_url == "https://remote.example.test/v1"
    assert runtime.llm.cfg.model == "remote-model"
    assert runtime.llm.cfg.api_key == "stub", "the local secret must survive the pull"

    r = client.put("/api/llm/config", json={"base_url": "https://after.example.test/v1"})
    assert r.status_code == 200, r.text
    assert runtime.llm.cfg.base_url == "https://after.example.test/v1"


# ------------------------------------------------------------------
# SYNC-6 — the cursor must not skip changes made during preflight
# ------------------------------------------------------------------


def test_preflight_persists_cursor_captured_before_the_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _app_obj, client, v = _app(tmp_path)
    _connect(v)
    drive = _FakeDrive()
    drive.install(monkeypatch)
    drive.change_after_listing = True

    assert client.post("/api/sync/preflight").status_code == 200

    store = SyncStateStore(v.root)
    try:
        cursor = store.start_page_token()
    finally:
        store.close()
    # The change that landed after the listing (clock 0 -> 1) was not
    # reconciled by this scan, so the next probe must still see it.
    assert cursor == "tok-0"


def test_drainer_pulled_config_snapshot_refreshes_live_settings(tmp_path: Path) -> None:
    """SYNC-2 — when a push settles in favor of Drive's settings snapshot,
    the running server picks the pulled values up."""
    from knowlet.config import config_path
    from knowlet.core.sync.tracked_files import CONFIG_SNAPSHOT_ENTITY_TYPE

    app, _client, v = _app(tmp_path)
    runtime = app.state.web_state.runtime
    text = config_path(v.root).read_text(encoding="utf-8")
    config_path(v.root).write_text(
        text.replace('model = "gpt-5.5"', 'model = "pulled-model"'), encoding="utf-8"
    )

    app.state.web_state.push_drainer.on_file_pulled(
        CONFIG_SNAPSHOT_ENTITY_TYPE, "config-public.toml", v.root / "unused"
    )

    assert runtime.llm.cfg.model == "pulled-model"


# ------------------------------------------------------------------
# SYNC-1 — reconnect must not overwrite local edits with Drive copies
# ------------------------------------------------------------------


def _seed_note(app: Any, *, title: str, body: str) -> Any:
    from knowlet.core.note import Note, new_id

    runtime = app.state.web_state.runtime
    note = Note(id=new_id(), title=title, body=body)
    runtime.vault.write_note(note)
    runtime.index.upsert_note(note, chunk_size=400, chunk_overlap=40)
    return note


def test_reconnect_preflight_keeps_locally_edited_card(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Disconnect wiped the rows; the card was edited offline; Drive still
    has the older copy. Preflight runs before the drainer's sweep."""
    from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE

    _app_obj, client, v = _app(tmp_path)
    _connect(v)
    drive = _FakeDrive()
    drive.install(monkeypatch)
    card = v.cards_dir / "01CARD.json"
    card.write_text('{"front": "edited offline"}', encoding="utf-8")
    drive.put(
        "DRIVE-CARD",
        drive_appdata_name(CARD_ENTITY_TYPE, "01CARD.json", vault_root=v.root),
        b'{"front": "old"}',
        "rev-1",
    )

    assert client.post("/api/sync/preflight").status_code == 200

    assert card.read_text(encoding="utf-8") == '{"front": "edited offline"}'
    row = _row(v, CARD_ENTITY_TYPE, "01CARD.json")
    # Queued for a first push, which settles against the Drive copy.
    assert row is not None and row.dirty is True and row.drive_file_id is None


def test_reconnect_preflight_keeps_locally_edited_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.note import Note

    app, client, v = _app(tmp_path)
    _connect(v)
    drive = _FakeDrive()
    drive.install(monkeypatch)
    note = _seed_note(app, title="Plan", body="edited offline")
    path = v.notes_dir / f"{note.id}.md"
    before = path.read_bytes()
    remote = Note(id=note.id, title="Plan", body="old body", created_at=note.created_at)
    drive.put(
        "DRIVE-NOTE",
        drive_appdata_name("note", f"{note.id}.md", vault_root=v.root),
        remote.to_markdown().encode("utf-8"),
        "rev-1",
    )

    assert client.post("/api/sync/preflight").status_code == 200

    assert path.read_bytes() == before
    row = _row(v, "note", note.id)
    # The first push compares against the Drive copy and raises a conflict.
    assert row is not None and row.dirty is True and row.drive_file_id is None


def test_reconnect_preflight_adopts_identical_note_without_rewriting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.note import Note

    app, client, v = _app(tmp_path)
    _connect(v)
    drive = _FakeDrive()
    drive.install(monkeypatch)
    note = _seed_note(app, title="Same", body="same body")
    path = v.notes_dir / f"{note.id}.md"
    before = path.read_bytes()
    # Same content; only bookkeeping frontmatter differs.
    remote = Note(
        id=note.id,
        title="Same",
        body="same body",
        created_at="2020-01-01T00:00:00Z",
        updated_at="2020-01-01T00:00:00Z",
    )
    drive.put(
        "DRIVE-NOTE",
        drive_appdata_name("note", f"{note.id}.md", vault_root=v.root),
        remote.to_markdown().encode("utf-8"),
        "rev-9",
    )

    assert client.post("/api/sync/preflight").status_code == 200

    assert path.read_bytes() == before
    row = _row(v, "note", note.id)
    assert row is not None
    assert (row.drive_file_id, row.last_known_etag, row.dirty) == ("DRIVE-NOTE", "rev-9", False)


def test_preflight_pull_of_clean_vault_file_backs_up_local_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.sync.tracked_files import CARD_ENTITY_TYPE

    _app_obj, client, v = _app(tmp_path)
    _connect(v)
    drive = _FakeDrive()
    drive.install(monkeypatch)
    card = v.cards_dir / "01CARD.json"
    card.write_text('{"front": "local v1"}', encoding="utf-8")
    _track(v, CARD_ENTITY_TYPE, "01CARD.json", drive_file_id="DRIVE-CARD", etag="rev-1")
    drive.put(
        "DRIVE-CARD",
        drive_appdata_name(CARD_ENTITY_TYPE, "01CARD.json", vault_root=v.root),
        b'{"front": "remote v2"}',
        "rev-2",
    )

    assert client.post("/api/sync/preflight").status_code == 200

    assert card.read_text(encoding="utf-8") == '{"front": "remote v2"}'
    backups = BackupStore(v.root).list_backups(
        entity_type=CARD_ENTITY_TYPE, entity_id="01CARD.json"
    )
    assert [b.path.read_bytes() for b in backups] == [b'{"front": "local v1"}']


# ------------------------------------------------------------------
# SYNC-5 — resolve-merge is conditional and bumps updated_at
# ------------------------------------------------------------------


class _MergeDrive:
    """Drive file behind the merge endpoints: bytes + head revision."""

    def __init__(self, body: bytes, rev: str) -> None:
        self.body = body
        self.rev = rev
        self.writes: list[bytes] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from knowlet.core.sync.files import DriveFile, RemoteVersionMismatchError

        def meta(file_id: str) -> DriveFile:
            return DriveFile(
                id=file_id,
                name="n.md",
                mime_type="text/markdown",
                modified_time="2026-12-01T00:00:00.000Z",
                head_revision_id=self.rev,
            )

        def write(file_id: str, content: bytes) -> DriveFile:
            self.writes.append(content)
            self.body = content
            self.rev = f"rev-merged-{len(self.writes)}"
            return meta(file_id)

        def conditional(
            _s: Any, *, file_id: str, content: bytes, expected_revision: str, **_kw: Any
        ) -> DriveFile:
            if expected_revision != self.rev:
                raise RemoteVersionMismatchError(
                    file_id=file_id, expected_revision=expected_revision, actual_revision=self.rev
                )
            return write(file_id, content)

        monkeypatch.setattr(
            "knowlet.core.sync.drive_client.DriveClient.service", lambda _self: object()
        )
        monkeypatch.setattr("knowlet.core.sync.files.download_file", lambda _s, _fid: self.body)
        monkeypatch.setattr("knowlet.core.sync.files.get_file_metadata", lambda _s, fid: meta(fid))
        monkeypatch.setattr("knowlet.core.sync.push.update_file_conditional", conditional)
        monkeypatch.setattr(
            "knowlet.core.sync.push.force_overwrite",
            lambda _s, *, file_id, content, **_kw: write(file_id, content),
        )


def _merge_setup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Any, Any, Any, Any]:
    from knowlet.core.note import Note

    app, client, v = _app(tmp_path)
    _connect(v)
    note = _seed_note(app, title="Plan", body="mine")
    theirs = Note(id=note.id, title="Plan", body="theirs", created_at=note.created_at)
    drive = _MergeDrive(theirs.to_markdown().encode("utf-8"), "rev-2")
    drive.install(monkeypatch)
    _track(v, "note", note.id, drive_file_id="DRIVE-N", etag="rev-1", dirty=True)
    return app, client, v, (note, drive)


def test_resolve_merge_refuses_when_remote_moved_while_merging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from knowlet.core.note import Note

    _app_obj, client, v, (note, drive) = _merge_setup(monkeypatch, tmp_path)
    bundle = client.get(f"/api/sync/conflict-bundle/{note.id}").json()
    assert bundle["current_drive_revision"] == "rev-2"
    # Another device edits the note while the merge editor is open.
    newer = Note(id=note.id, title="Plan", body="theirs, edited again")
    drive.body = newer.to_markdown().encode("utf-8")
    drive.rev = "rev-3"
    path = v.notes_dir / f"{note.id}.md"
    local_before = path.read_bytes()

    r = client.post(
        f"/api/sync/resolve-merge/{note.id}",
        json={
            "merged_text": "mine + theirs",
            "current_drive_revision": bundle["current_drive_revision"],
        },
    )

    assert r.status_code == 409, r.text
    assert drive.writes == [], "the newer remote edit must not be overwritten"
    assert path.read_bytes() == local_before


def test_resolve_merge_bumps_updated_at_so_stale_editor_saves_conflict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _app_obj, client, v, (note, drive) = _merge_setup(monkeypatch, tmp_path)
    editor = client.get(f"/api/notes/{note.id}").json()
    bundle = client.get(f"/api/sync/conflict-bundle/{note.id}").json()

    r = client.post(
        f"/api/sync/resolve-merge/{note.id}",
        json={
            "merged_text": "mine + theirs",
            "current_drive_revision": bundle["current_drive_revision"],
        },
    )
    assert r.status_code == 200, r.text
    assert drive.writes, "the merge must reach Drive"

    merged = client.get(f"/api/notes/{note.id}").json()
    assert merged["body"].strip() == "mine + theirs"
    assert merged["updated_at"] != editor["updated_at"]
    # The editor still holds the pre-merge text and its old base.
    r = client.put(
        f"/api/notes/{note.id}",
        json={
            "title": editor["title"],
            "tags": [],
            "body": editor["body"] + " typed",
            "base_updated_at": editor["updated_at"],
        },
    )
    assert r.status_code == 409
    assert "mine + theirs" in (v.notes_dir / f"{note.id}.md").read_text(encoding="utf-8")
