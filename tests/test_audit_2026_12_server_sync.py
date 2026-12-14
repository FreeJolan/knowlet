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

from fastapi.testclient import TestClient

from knowlet.config import KnowletConfig, save_config
from knowlet.core.audit_log import AuditEventStore
from knowlet.core.backups import BackupStore
from knowlet.core.sync.credentials import SyncCredentials, save_credentials
from knowlet.core.sync.oauth import SCOPES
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
