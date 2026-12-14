"""Regression tests for Responses status handling (2026-12 audit, AI-3).

A failed / errored / cut-off Responses reply used to be treated as a normal
answer: streaming ignored ``response.failed`` / ``response.incomplete`` /
``error`` events, ``chat()`` never looked at ``status``, and the dict
fallback of ``response_output_text`` returned reasoning text as the answer.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from knowlet.config import KnowletConfig, LLMConfig, save_config
from knowlet.core import digest_pull as digest_pull_mod
from knowlet.core.digest_pull import pull_digest_sources
from knowlet.core.digest_sources import DigestSource, DigestSourceStore
from knowlet.core.events import ReplyChunkEvent, ReplyDoneEvent
from knowlet.core.llm import AssistantMessage, LLMClient, response_output_text
from knowlet.core.mining.sources import SourceItem
from knowlet.core.vault import Vault


class _FakeResponses:
    def __init__(self, response: Any = None, stream: list[Any] | None = None) -> None:
        self.response = response
        self.stream = stream or []
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if kwargs.get("stream"):
            return iter(self.stream)
        return self.response


class _FakeOpenAI:
    def __init__(self, responses: _FakeResponses) -> None:
        self.responses = responses


def _client(responses: _FakeResponses) -> LLMClient:
    client = LLMClient(LLMConfig(api_key="stub", model="gpt-5.5", max_tokens=123))
    client._client = _FakeOpenAI(responses)  # type: ignore[assignment]
    return client


def _message(text: str) -> dict[str, Any]:
    return {"type": "message", "content": [{"type": "output_text", "text": text}]}


def _reasoning(text: str) -> dict[str, Any]:
    return {
        "type": "reasoning",
        "summary": [],
        "content": [{"type": "reasoning_text", "text": text}],
    }


# ------------------------------------------------------------ chat()


def test_chat_raises_when_the_response_failed() -> None:
    client = _client(
        _FakeResponses(
            {
                "status": "failed",
                "error": {"code": "server_error", "message": "upstream exploded"},
                "output": [],
            }
        )
    )
    with pytest.raises(RuntimeError, match="upstream exploded"):
        client.chat([{"role": "user", "content": "hi"}])


def test_chat_flags_an_incomplete_response() -> None:
    client = _client(
        _FakeResponses(
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [_message('{"title": "cut')],
            }
        )
    )
    msg = client.chat([{"role": "user", "content": "hi"}])
    assert getattr(msg, "incomplete", False) is True
    assert getattr(msg, "incomplete_reason", None) == "max_output_tokens"


def test_chat_complete_response_is_not_flagged() -> None:
    client = _client(_FakeResponses({"status": "completed", "output": [_message("ok")]}))
    msg = client.chat([{"role": "user", "content": "hi"}])
    assert msg.content == "ok"
    assert msg.incomplete is False


def test_reasoning_text_is_never_returned_as_the_answer() -> None:
    resp = {
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "output": [_reasoning("private chain of thought")],
    }
    assert response_output_text(resp) == ""
    mixed = {"output": [_reasoning("thinking..."), _message("the answer")]}
    assert response_output_text(mixed) == "the answer"


# ------------------------------------------------------------ chat_stream()


def test_stream_raises_on_response_failed_event() -> None:
    client = _client(
        _FakeResponses(
            stream=[
                {"type": "response.output_text.delta", "delta": "par"},
                {
                    "type": "response.failed",
                    "response": {
                        "status": "failed",
                        "error": {"code": "server_error", "message": "model crashed"},
                        "output": [],
                    },
                },
            ]
        )
    )
    with pytest.raises(RuntimeError, match="model crashed"):
        list(client.chat_stream([{"role": "user", "content": "hi"}]))


def test_stream_raises_on_error_event() -> None:
    client = _client(
        _FakeResponses(
            stream=[{"type": "error", "code": "rate_limit_exceeded", "message": "slow down"}]
        )
    )
    with pytest.raises(RuntimeError, match="slow down"):
        list(client.chat_stream([{"role": "user", "content": "hi"}]))


def test_stream_flags_an_incomplete_response() -> None:
    client = _client(
        _FakeResponses(
            stream=[
                {"type": "response.output_text.delta", "delta": "partial"},
                {
                    "type": "response.incomplete",
                    "response": {
                        "status": "incomplete",
                        "incomplete_details": {"reason": "max_output_tokens"},
                        "output": [_message("partial")],
                    },
                },
            ]
        )
    )
    events = list(client.chat_stream([{"role": "user", "content": "hi"}]))
    assert [e.text for e in events if isinstance(e, ReplyChunkEvent)] == ["partial"]
    done = events[-1]
    assert isinstance(done, ReplyDoneEvent)
    assert getattr(done, "incomplete", False) is True


# ------------------------------------------------------------ digest RSS


def _ready_vault(tmp_path) -> Vault:
    vault = Vault(tmp_path)
    vault.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    cfg.llm.api_key = "stub"
    save_config(vault.root, cfg)
    return vault


def _feed(n: int) -> list[SourceItem]:
    return [
        SourceItem(
            source_url="https://feeds.example/rss.xml",
            item_id=f"entry-{i}",
            title=f"Entry {i}",
            url=f"https://feeds.example/{i}",
            published=None,
            content=f"body {i}",
        )
        for i in range(n)
    ]


def _normalized(title: str) -> str:
    return json.dumps({"title": title, "summary": f"summary of {title}", "confidence": "high"})


class _GoodLLM:
    def __init__(self) -> None:
        self.calls = 0

    def chat(self, messages, tools=None, max_tokens=None, temperature=None):
        self.calls += 1
        return AssistantMessage(content=_normalized(f"item {self.calls}"), tool_calls=[])


def _rss_source(vault: Vault) -> DigestSource:
    source = DigestSource(name="Feed", kind="rss", url="https://feeds.example/rss.xml")
    DigestSourceStore(vault.digest_sources_dir).save(source)
    return source


def test_digest_incomplete_reply_does_not_consume_feed_entries(tmp_path, monkeypatch) -> None:
    vault = _ready_vault(tmp_path)
    source = _rss_source(vault)
    monkeypatch.setattr(digest_pull_mod, "fetch_source", lambda spec: _feed(3))
    truncated = _client(
        _FakeResponses(
            {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [_message('{"title": "Entry 0", "summ')],
            }
        )
    )

    first = pull_digest_sources(vault=vault, llm=truncated, source_ids=[source.id])
    assert first.created == 0

    again = _GoodLLM()
    second = pull_digest_sources(vault=vault, llm=again, source_ids=[source.id])  # type: ignore[arg-type]
    assert again.calls == 3
    assert second.created == 3


def test_digest_empty_reply_does_not_consume_feed_entries(tmp_path, monkeypatch) -> None:
    vault = _ready_vault(tmp_path)
    source = _rss_source(vault)
    monkeypatch.setattr(digest_pull_mod, "fetch_source", lambda spec: _feed(2))

    class EmptyLLM:
        def chat(self, messages, tools=None, max_tokens=None, temperature=None):
            return AssistantMessage(content="", tool_calls=[])

    pull_digest_sources(vault=vault, llm=EmptyLLM(), source_ids=[source.id])  # type: ignore[arg-type]

    again = _GoodLLM()
    pull_digest_sources(vault=vault, llm=again, source_ids=[source.id])  # type: ignore[arg-type]
    assert again.calls == 2


def test_digest_normalizer_asks_for_an_adequate_output_budget(tmp_path, monkeypatch) -> None:
    vault = _ready_vault(tmp_path)
    source = _rss_source(vault)
    monkeypatch.setattr(digest_pull_mod, "fetch_source", lambda spec: _feed(1))
    budgets: list[int | None] = []

    class RecordingLLM(_GoodLLM):
        cfg = LLMConfig(api_key="stub", max_tokens=1024)

        def chat(self, messages, tools=None, max_tokens=None, temperature=None):
            budgets.append(max_tokens)
            return super().chat(messages, tools, max_tokens, temperature)

    pull_digest_sources(vault=vault, llm=RecordingLLM(), source_ids=[source.id])  # type: ignore[arg-type]
    assert budgets and budgets[0] is not None and budgets[0] > 1024


def test_digest_content_filtered_entry_is_skipped_not_retried_forever(
    tmp_path, monkeypatch
) -> None:
    """A content-filter cut-off is about the entry itself: it is recorded and
    marked seen like an unusable reply, so the source does not stall on it."""
    vault = _ready_vault(tmp_path)
    source = _rss_source(vault)
    monkeypatch.setattr(digest_pull_mod, "fetch_source", lambda spec: _feed(2))

    class FilteredFirst(_GoodLLM):
        def chat(self, messages, tools=None, max_tokens=None, temperature=None):
            if self.calls == 0:
                self.calls += 1
                return AssistantMessage(
                    content="", incomplete=True, incomplete_reason="content_filter"
                )
            return super().chat(messages, tools, max_tokens, temperature)

    report = pull_digest_sources(vault=vault, llm=FilteredFirst(), source_ids=[source.id])  # type: ignore[arg-type]
    assert report.created == 1 and report.skipped == 1
    stored = DigestSourceStore(vault.digest_sources_dir).get(source.id)
    assert stored is not None and stored.pull_status == "ok"

    again = _GoodLLM()
    pull_digest_sources(vault=vault, llm=again, source_ids=[source.id])  # type: ignore[arg-type]
    assert again.calls == 0
