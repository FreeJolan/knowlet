"""Regression tests (2026-12 audit, AI-8): renaming a digest source or a Raw
Info item changes its ``<id>-<slug>.json`` filename. The old local file was
removed, but no Drive delete was queued, so the stale copy stayed on Drive
and a restore brought back two files with the same id."""

from __future__ import annotations

from pathlib import Path

from knowlet.core.digest_items import RawInfo, RawInfoStore
from knowlet.core.digest_sources import DigestSource, DigestSourceStore
from knowlet.core.sync.credentials import SyncCredentials, credentials_path, save_credentials
from knowlet.core.sync.oauth import SCOPES
from knowlet.core.sync.push import DIGEST_SOURCE_ENTITY_TYPE, RAW_INFO_ENTITY_TYPE
from knowlet.core.sync.state import FileState, SyncStateStore
from knowlet.core.vault import Vault


def _vault(tmp_path: Path) -> Vault:
    vault = Vault(tmp_path)
    vault.init_layout()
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
    return vault


def _mark_synced(vault: Vault, entity_type: str, filename: str, drive_id: str) -> None:
    state = SyncStateStore(vault.root)
    try:
        state.upsert_file_state(
            FileState(
                entity_type=entity_type,
                entity_id=filename,
                drive_file_id=drive_id,
                last_known_etag="rev-1",
                last_synced_at="2026-12-01T00:00:00Z",
                dirty=False,
            )
        )
    finally:
        state.close()


def _state(vault: Vault, entity_type: str, filename: str):
    state = SyncStateStore(vault.root)
    try:
        return state.get_file_state(entity_type, filename)
    finally:
        state.close()


def test_renaming_a_digest_source_queues_a_drive_delete_for_the_old_file(tmp_path) -> None:
    vault = _vault(tmp_path)
    store = DigestSourceStore(vault.digest_sources_dir)
    source = DigestSource(name="AI feed", kind="rss", url="https://example.com/feed.xml")
    old_path = store.save(source)
    _mark_synced(vault, DIGEST_SOURCE_ENTITY_TYPE, old_path.name, "DRIVE-OLD")

    source.name = "Machine learning feed"
    new_path = store.save(source)

    assert new_path.name != old_path.name
    assert not old_path.exists() and new_path.exists()
    old = _state(vault, DIGEST_SOURCE_ENTITY_TYPE, old_path.name)
    assert old is not None and old.delete_intent == "hard"
    new = _state(vault, DIGEST_SOURCE_ENTITY_TYPE, new_path.name)
    assert new is not None and new.dirty is True


def test_renaming_a_raw_info_item_queues_a_drive_delete_for_the_old_file(tmp_path) -> None:
    vault = _vault(tmp_path)
    store = RawInfoStore(vault.digest_items_dir)
    item = RawInfo(
        source_id="source-1",
        source_name="AI feed",
        source_kind="rss",
        item_key="rss:item-1",
        title="Original title",
        url="https://example.com/item",
        summary="s",
    )
    old_path = store.save(item)
    _mark_synced(vault, RAW_INFO_ENTITY_TYPE, old_path.name, "DRIVE-OLD-ITEM")

    item.title = "Edited title"
    new_path = store.save(item)

    assert new_path.name != old_path.name
    assert not old_path.exists() and new_path.exists()
    old = _state(vault, RAW_INFO_ENTITY_TYPE, old_path.name)
    assert old is not None and old.delete_intent == "hard"
