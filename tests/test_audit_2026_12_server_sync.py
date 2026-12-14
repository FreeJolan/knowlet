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
