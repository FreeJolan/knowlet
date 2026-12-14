"""Regression test (2026-12 audit, AI-9): the approve_draft tool writes a
note, so it must mark that note dirty for sync like commit_note_draft and
the web approve endpoints do. Otherwise the draft delete synced at once but
the new note only after the next launch's sweep."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from knowlet.config import KnowletConfig
from knowlet.core.card_store import CardStore
from knowlet.core.drafts import Draft, DraftStore
from knowlet.core.embedding import make_backend
from knowlet.core.index import Index
from knowlet.core.mining.task_store import TaskStore
from knowlet.core.note import new_id
from knowlet.core.tools import approve_draft as approve_draft_tool
from knowlet.core.tools._registry import ToolContext
from knowlet.core.vault import Vault


def _ctx(tmp_path: Path) -> ToolContext:
    v = Vault(tmp_path)
    v.init_layout()
    cfg = KnowletConfig()
    backend = make_backend("dummy", "x", 16)
    cfg.embedding.dim = backend.dim
    idx = Index(v.db_path, backend)
    idx.connect()
    return ToolContext(
        vault=v,
        index=idx,
        config=cfg,
        cards=CardStore(v.cards_dir),
        tasks=TaskStore(v.tasks_dir),
        drafts=DraftStore(v.drafts_dir),
    )


def test_approve_draft_tool_marks_the_new_note_dirty(tmp_path: Path) -> None:
    dirty: list[str] = []
    ctx = replace(_ctx(tmp_path), mark_note_dirty=dirty.append)
    draft = Draft(id=new_id(), title="Mined item", body="valuable body")
    ctx.drafts.save(draft)

    out = approve_draft_tool.TOOL.handler({"draft_id": draft.id}, ctx)

    assert "error" not in out, out
    assert dirty == [out["note_id"]]


def test_approve_draft_tool_without_sync_marker_still_approves(tmp_path: Path) -> None:
    ctx = _ctx(tmp_path)
    draft = Draft(id=new_id(), title="Mined item", body="valuable body")
    ctx.drafts.save(draft)

    out = approve_draft_tool.TOOL.handler({"draft_id": draft.id}, ctx)

    assert "error" not in out, out
    assert ctx.drafts.get(draft.id) is None
