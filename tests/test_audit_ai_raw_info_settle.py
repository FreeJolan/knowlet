"""Regression tests (2026-12 audit, AI-7): settling a Raw Info item that
already left the review queue must not create a second draft.

An included item's draft was deleted when it was committed, so
create_note_draft_from_info made a fresh draft and flipped the status back
to "drafted" — the same source could then be committed twice.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from knowlet.chat.digest_draft import create_note_draft_from_info
from knowlet.chat.raw_info_tools import CREATE_NOTE_DRAFT_FROM_INFO_TOOL
from knowlet.config import KnowletConfig, save_config
from knowlet.core.digest_items import RawInfo, RawInfoStore
from knowlet.core.digest_review import DigestReviewError
from knowlet.core.drafts import DraftStore
from knowlet.core.embedding import make_backend
from knowlet.core.index import Index
from knowlet.core.vault import Vault


class _NeverCalledLLM:
    def chat(self, *args, **kwargs):
        raise AssertionError("no draft should be generated for a settled item")


def _cfg() -> KnowletConfig:
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    cfg.llm.api_key = "stub"
    return cfg


def _vault(tmp_path: Path) -> Vault:
    vault = Vault(tmp_path)
    vault.init_layout()
    save_config(vault.root, _cfg())
    return vault


def _item(store: RawInfoStore, status: str) -> RawInfo:
    item = RawInfo(
        source_id="s",
        source_name="Feed",
        source_kind="rss",
        item_key=f"rss:{status}",
        title="Settled article",
        url="https://example.com/a",
        summary="s",
    )
    item.status = status  # type: ignore[assignment]
    if status == "included":
        item.note_id = "01NOTEALREADYCOMMITTED00"
        item.note_draft_id = "01DRAFTDELETEDONCOMMIT00"
    store.save(item)
    return item


@pytest.mark.parametrize("status", ["included", "discarded"])
def test_settled_item_is_refused_without_a_new_draft(tmp_path: Path, status: str) -> None:
    vault = _vault(tmp_path)
    index = Index(vault.db_path, make_backend("dummy", "x", 16))
    index.connect()
    store = RawInfoStore(vault.digest_items_dir)
    item = _item(store, status)
    drafts = DraftStore(vault.drafts_dir)

    with pytest.raises(DigestReviewError):
        create_note_draft_from_info(
            llm=_NeverCalledLLM(),
            vault=vault,
            index=index,
            drafts=drafts,
            item_store=store,
            info_id=item.id,
        )

    assert drafts.all_drafts() == []
    loaded = store.get(item.id)
    assert loaded is not None and loaded.status == status


def test_tool_reports_the_refusal_as_an_error_payload(tmp_path: Path) -> None:
    from knowlet.web.server import create_app

    vault = _vault(tmp_path)
    store = RawInfoStore(vault.digest_items_dir)
    item = _item(store, "included")
    client = TestClient(create_app(vault, _cfg()))
    runtime = client.app.state.web_state.runtime_or_init()
    runtime.ctx.llm = _NeverCalledLLM()  # type: ignore[assignment]

    out = CREATE_NOTE_DRAFT_FROM_INFO_TOOL.handler({"info_id": item.id}, runtime.ctx)
    assert "error" in out
    assert DraftStore(vault.drafts_dir).all_drafts() == []


def test_draft_endpoint_rejects_an_included_item(tmp_path: Path) -> None:
    from knowlet.web.server import create_app

    vault = _vault(tmp_path)
    store = RawInfoStore(vault.digest_items_dir)
    item = _item(store, "included")
    client = TestClient(create_app(vault, _cfg()))
    runtime = client.app.state.web_state.runtime_or_init()
    runtime.llm = _NeverCalledLLM()  # type: ignore[assignment]

    res = client.post(f"/api/digest/items/{item.id}/draft", json={"history": []})
    assert res.status_code == 409, res.text
    assert DraftStore(vault.drafts_dir).all_drafts() == []
    loaded = store.get(item.id)
    assert loaded is not None and loaded.status == "included"
