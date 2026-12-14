"""Regression tests (2026-12 audit, AI-6) for the edit-proposal / reject-all
routers that run draft / note tools without asking the model.

The proposal routers matched substrings ("diff" in "difference", "fix" in
"prefix", "edit" in "credit") and ignored questions, so questions were
routed to propose_*_edit, which overwrote any pending diff and left the
question unanswered. The reject-all router fired on partial requests.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from knowlet.chat.note_chat import wants_current_note_edit_proposal
from knowlet.chat.raw_info_chat import (
    wants_current_draft_edit_proposal,
    wants_reject_all_draft_diff,
)
from knowlet.config import KnowletConfig, save_config
from knowlet.core.digest_items import RawInfo, RawInfoStore
from knowlet.core.drafts import Draft, DraftStore
from knowlet.core.events import ReplyChunkEvent, ReplyDoneEvent
from knowlet.core.llm import AssistantMessage
from knowlet.core.note import Note, new_id
from knowlet.core.vault import Vault

_NOT_EDIT_REQUESTS = [
    "What is the difference between RAG and fine-tuning?",
    "what's the difference between these two drafts",
    "Is the prefix sum explained correctly?",
    "who gets credit for this idea",
    "这段需要修改吗？",  # noqa: RUF001
    "这段需要修改吗?",
    "要不要润色一下?",
    "不要修改这段,只解释一下",
    "don't edit it yet",
]


@pytest.mark.parametrize("text", _NOT_EDIT_REQUESTS)
def test_draft_proposal_router_ignores_questions_negations_and_substrings(text: str) -> None:
    assert not wants_current_draft_edit_proposal(text)


@pytest.mark.parametrize("text", _NOT_EDIT_REQUESTS)
def test_note_proposal_router_ignores_questions_negations_and_substrings(text: str) -> None:
    assert not wants_current_note_edit_proposal(text)


@pytest.mark.parametrize(
    "text",
    [
        "修改第二段",
        "帮我润色一下",
        "请把这段改写得更清晰",
        "rewrite the intro",
        "Fix the typo in paragraph 2",
        "Please revise this draft",
        "show me a diff for a shorter intro",
    ],
)
def test_draft_proposal_router_keeps_plain_edit_requests(text: str) -> None:
    assert wants_current_draft_edit_proposal(text)


@pytest.mark.parametrize(
    "text",
    [
        "请为这篇笔记生成一个可在 diff 中审阅的最小改写提案",
        "请为这篇笔记生成一个可在 diff 中审阅的最小改写提案,不要直接把整篇改写正文贴在聊天里。",
        "帮我把这篇笔记改写得更清楚",
        "rewrite the intro, but don't touch the conclusion",
        "Edit the summary to be shorter",
    ],
)
def test_note_proposal_router_keeps_plain_edit_requests(text: str) -> None:
    assert wants_current_note_edit_proposal(text)


@pytest.mark.parametrize(
    "text",
    [
        "discard the second paragraph",
        "撤回第二段的改动",
        "revert the intro change",
        "reject the change to the title",
        "撤回标题的修改",
    ],
)
def test_reject_all_router_ignores_partial_requests(text: str) -> None:
    assert not wants_reject_all_draft_diff(text)


@pytest.mark.parametrize(
    "text",
    [
        "reject all",
        "Reject all changes",
        "discard all changes",
        "撤回所有修改",
        "全部撤回",
        "撤回全部改动吧",
        "撤回",
        "revert",
        "放弃修改",
    ],
)
def test_reject_all_router_keeps_whole_diff_commands(text: str) -> None:
    assert wants_reject_all_draft_diff(text)


# ------------------------------------------------- HTTP integration (web)


def _parse_sse(text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for block in text.strip().split("\n\n"):
        block = block.strip()
        if block.startswith("data:"):
            events.append(json.loads(block[len("data:") :].strip()))
    return events


class _DiscussOnlyLLM:
    def __init__(self) -> None:
        self.streamed = False

    def chat_stream(self, messages, tools=None, max_tokens=None, temperature=None, role=None):
        self.streamed = True
        yield ReplyChunkEvent(text="model answer")
        yield ReplyDoneEvent(final_text="model answer")

    def chat(self, messages, tools=None, max_tokens=None, temperature=None):
        return AssistantMessage(content=json.dumps({"new_body": "overwritten proposal"}))


def _ready(tmp_path: Path) -> tuple[Vault, KnowletConfig]:
    vault = Vault(tmp_path)
    vault.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    cfg.llm.api_key = "stub"
    save_config(vault.root, cfg)
    return vault, cfg


def _raw_info_with_pending_diff(vault: Vault) -> tuple[RawInfo, Draft]:
    draft = Draft(
        id=new_id(),
        title="Digest draft",
        body="draft body",
        pending_diff_base="draft body",
        pending_diff_body="pending reviewed proposal",
    )
    DraftStore(vault.drafts_dir).save(draft)
    item = RawInfo(
        source_id="source-1",
        source_name="Feed",
        source_kind="rss",
        item_key="rss:x",
        title="Raw item",
        url="https://example.com/raw",
        summary="s",
    )
    item.note_draft_id = draft.id
    item.status = "drafted"
    RawInfoStore(vault.digest_items_dir).save(item)
    return item, draft


@pytest.mark.parametrize(
    "text",
    ["What is the difference between the draft and the source?", "修改第二段"],
)
def test_raw_info_chat_never_overwrites_a_pending_draft_diff(tmp_path: Path, text: str) -> None:
    from knowlet.web.server import create_app

    vault, cfg = _ready(tmp_path)
    item, draft = _raw_info_with_pending_diff(vault)
    client = TestClient(create_app(vault, cfg))
    runtime = client.app.state.web_state.runtime_or_init()
    llm = _DiscussOnlyLLM()
    runtime.llm = llm  # type: ignore[assignment]

    with client.stream(
        "POST",
        f"/api/chat/raw-info/{item.id}/stream",
        json={"text": text, "history": []},
    ) as res:
        body = "".join(res.iter_text())

    assert res.status_code == 200, body
    names = [e.get("name") for e in _parse_sse(body) if e["type"] == "tool_call"]
    assert "propose_current_draft_edit" not in names
    assert llm.streamed
    after = DraftStore(vault.drafts_dir).get(draft.id)
    assert after is not None
    assert after.pending_diff_body == "pending reviewed proposal"


def test_note_chat_edit_request_does_not_replace_a_pending_diff(tmp_path: Path) -> None:
    from knowlet.web.server import create_app

    vault, cfg = _ready(tmp_path)
    note = Note(id=new_id(), title="RAG", body="RAG puts everything into the prompt.")
    vault.write_note(note)
    client = TestClient(create_app(vault, cfg))
    runtime = client.app.state.web_state.runtime_or_init()
    llm = _DiscussOnlyLLM()
    runtime.llm = llm  # type: ignore[assignment]
    runtime.session.llm = llm  # type: ignore[assignment]

    r = client.post(
        f"/api/chat/note/{note.id}/stream",
        json={
            "text": "改写第二段",
            "pending_edit": {
                "old_body": "RAG puts everything into the prompt.",
                "new_body": "RAG retrieves relevant chunks, then generates.",
            },
        },
    )
    assert r.status_code == 200
    names = [e.get("name") for e in _parse_sse(r.text) if e["type"] == "tool_call"]
    assert "propose_current_note_edit" not in names
    assert llm.streamed
