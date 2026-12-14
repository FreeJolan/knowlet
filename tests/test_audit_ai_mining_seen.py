"""Regression tests (2026-12 audit, AI-1): a mining run must not mark feed
items seen when the LLM never gave a complete answer for them."""

from __future__ import annotations

import json
from pathlib import Path

from knowlet.config import KnowletConfig, LLMConfig, save_config
from knowlet.core.drafts import DraftStore
from knowlet.core.llm import AssistantMessage
from knowlet.core.mining import runner as runner_mod
from knowlet.core.mining.extractor import extract_one
from knowlet.core.mining.runner import _load_seen, run_task
from knowlet.core.mining.sources import SourceItem
from knowlet.core.mining.task import MiningTask, Schedule, SourceSpec
from knowlet.core.vault import Vault


def _ready_vault(tmp_path: Path) -> Vault:
    v = Vault(tmp_path)
    v.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    save_config(v.root, cfg)
    return v


def _items(n: int) -> list[SourceItem]:
    return [
        SourceItem(
            source_url="https://feed",
            item_id=f"item-{i}",
            title=f"Item {i}",
            url=f"https://x/{i}",
            published=None,
            content=f"content {i} " * 20,
        )
        for i in range(n)
    ]


def _task(task_id: str) -> MiningTask:
    return MiningTask(
        id=task_id,
        name="feed task",
        sources=[SourceSpec(type="rss", url="https://feed")],
        schedule=Schedule(every="1h"),
        prompt="summarize",
        max_pending_drafts=None,
    )


def _good(title: str) -> AssistantMessage:
    return AssistantMessage(
        content=json.dumps({"title": title, "tags": ["t"], "body": f"body of {title}"}),
        tool_calls=[],
    )


class _ScriptedLLM:
    """Replies in order: an Exception instance is raised, anything else is
    returned; once the script runs out every call gets a valid draft."""

    cfg = LLMConfig(api_key="stub", max_tokens=1024)

    def __init__(self, script: list[object] | None = None) -> None:
        self.script = list(script or [])
        self.calls = 0
        self.budgets: list[int | None] = []

    def chat(self, messages, tools=None, max_tokens=None, temperature=None):
        self.calls += 1
        self.budgets.append(max_tokens)
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            assert isinstance(step, AssistantMessage)
            return step
        return _good(f"Draft {self.calls}")


def test_provider_outage_leaves_items_unseen_for_the_next_run(tmp_path, monkeypatch):
    v = _ready_vault(tmp_path)
    monkeypatch.setattr(runner_mod, "fetch_source", lambda spec: _items(3))
    drafts = DraftStore(v.drafts_dir)

    down = _ScriptedLLM([ConnectionError("proxy down")] * 3)
    report = run_task(_task("t-outage"), v, down, drafts=drafts)  # type: ignore[arg-type]
    assert report.drafts_created == 0
    assert report.errors
    assert _load_seen(v, "t-outage") == set()

    recovered = _ScriptedLLM()
    second = run_task(_task("t-outage"), v, recovered, drafts=drafts)  # type: ignore[arg-type]
    assert second.drafts_created == 3


def test_run_stops_at_the_first_provider_error(tmp_path, monkeypatch):
    v = _ready_vault(tmp_path)
    monkeypatch.setattr(runner_mod, "fetch_source", lambda spec: _items(3))
    llm = _ScriptedLLM([_good("first"), ConnectionError("proxy down")])

    report = run_task(_task("t-stop"), v, llm, drafts=DraftStore(v.drafts_dir))  # type: ignore[arg-type]
    assert report.drafts_created == 1
    assert llm.calls == 2  # the third item is not sent into the outage
    assert _load_seen(v, "t-stop") == {"item-0"}


def test_truncated_reply_does_not_mark_the_item_seen(tmp_path, monkeypatch):
    v = _ready_vault(tmp_path)
    monkeypatch.setattr(runner_mod, "fetch_source", lambda spec: _items(1))
    cut = AssistantMessage(
        content='{"title": "Half', incomplete=True, incomplete_reason="max_output_tokens"
    )
    run_task(_task("t-cut"), v, _ScriptedLLM([cut]), drafts=DraftStore(v.drafts_dir))  # type: ignore[arg-type]
    assert _load_seen(v, "t-cut") == set()


def test_empty_reply_does_not_mark_the_item_seen(tmp_path, monkeypatch):
    v = _ready_vault(tmp_path)
    monkeypatch.setattr(runner_mod, "fetch_source", lambda spec: _items(1))
    empty = AssistantMessage(content="")
    run_task(_task("t-empty"), v, _ScriptedLLM([empty]), drafts=DraftStore(v.drafts_dir))  # type: ignore[arg-type]
    assert _load_seen(v, "t-empty") == set()


def test_bad_json_from_a_complete_reply_is_still_marked_seen(tmp_path, monkeypatch):
    v = _ready_vault(tmp_path)
    monkeypatch.setattr(runner_mod, "fetch_source", lambda spec: _items(2))
    prose = AssistantMessage(content="Sure! Here is a summary of the article.")
    llm = _ScriptedLLM([prose])
    report = run_task(_task("t-prose"), v, llm, drafts=DraftStore(v.drafts_dir))  # type: ignore[arg-type]
    assert report.drafts_created == 1
    assert _load_seen(v, "t-prose") == {"item-0", "item-1"}


def test_decline_and_content_filter_are_marked_seen(tmp_path, monkeypatch):
    v = _ready_vault(tmp_path)
    monkeypatch.setattr(runner_mod, "fetch_source", lambda spec: _items(2))
    declined = AssistantMessage(content=json.dumps({"title": "", "tags": [], "body": ""}))
    filtered = AssistantMessage(content="", incomplete=True, incomplete_reason="content_filter")
    llm = _ScriptedLLM([declined, filtered])
    report = run_task(_task("t-decline"), v, llm, drafts=DraftStore(v.drafts_dir))  # type: ignore[arg-type]
    assert report.skipped_empty == 2
    assert _load_seen(v, "t-decline") == {"item-0", "item-1"}


def test_extract_one_asks_for_an_adequate_output_budget():
    llm = _ScriptedLLM()
    result = extract_one(_task("t-budget"), _items(1)[0], llm)  # type: ignore[arg-type]
    assert result.draft is not None
    budget = llm.budgets[0]
    assert budget is not None and budget > llm.cfg.max_tokens
