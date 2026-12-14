"""Regression tests (2026-12 audit, AI-2): a proxy that sends the whole reply
only in ``response.completed`` (no text deltas) must still produce a reply
in the streaming chat turn and in the saved history."""

from __future__ import annotations

from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

from knowlet.chat.session import ChatSession
from knowlet.config import LLMConfig
from knowlet.core.events import ReplyChunkEvent, ReplyDoneEvent, TurnDoneEvent
from knowlet.core.llm import LLMClient
from knowlet.core.tools._registry import Registry


def _session(llm: Any) -> ChatSession:
    return ChatSession(
        llm=llm,
        registry=Registry(),
        ctx=SimpleNamespace(per_turn={}),  # type: ignore[arg-type]
        system_prompt="sys",
    )


class _FinalTextOnlyLLM:
    def chat_stream(self, messages, tools=None, max_tokens=None, temperature=None) -> Iterator[Any]:
        yield ReplyDoneEvent(final_text="the whole answer")


def test_reply_delivered_only_as_final_text_is_streamed_and_saved() -> None:
    session = _session(_FinalTextOnlyLLM())
    events = list(session.user_turn_stream("hi"))

    assert [e.text for e in events if isinstance(e, ReplyChunkEvent)] == ["the whole answer"]
    assert isinstance(events[-1], TurnDoneEvent)
    assert events[-1].final_text == "the whole answer"
    assert session.history[-1] == {"role": "assistant", "content": "the whole answer"}


class _FakeResponses:
    def __init__(self, stream: list[Any]) -> None:
        self.stream = stream

    def create(self, **kwargs: Any) -> Any:
        return iter(self.stream)


def test_completed_only_proxy_reply_reaches_the_turn_without_reasoning() -> None:
    llm = LLMClient(LLMConfig(api_key="stub", model="m"))
    llm._client = SimpleNamespace(  # type: ignore[assignment]
        responses=_FakeResponses(
            [
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "output": [
                            {
                                "type": "reasoning",
                                "summary": [],
                                "content": [{"type": "reasoning_text", "text": "hidden"}],
                            },
                            {
                                "type": "message",
                                "content": [{"type": "output_text", "text": "visible answer"}],
                            },
                        ],
                    },
                }
            ]
        )
    )
    session = _session(llm)
    events = list(session.user_turn_stream("hi"))

    assert [e.text for e in events if isinstance(e, ReplyChunkEvent)] == ["visible answer"]
    assert events[-1] == TurnDoneEvent(final_text="visible answer")
    assert session.history[-1]["content"] == "visible answer"
