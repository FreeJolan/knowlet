"""Regression tests (2026-12 audit, AI-10): when grading fails (LLM down,
empty reply, bad JSON) the answer used to get the pass score 3, so wrong
answers counted as correct and session_score was inflated. A failed grade
is now ai_score=None + grading_failed, and it is left out of the totals."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from knowlet.config import KnowletConfig, save_config
from knowlet.core.llm import AssistantMessage
from knowlet.core.note import Note, new_id
from knowlet.core.quiz import QuizQuestion, QuizSession, aggregate_score, grade_answer
from knowlet.core.quiz_store import QuizStore
from knowlet.core.vault import Vault


def _q() -> QuizQuestion:
    return QuizQuestion(type="recall", question="Q?", reference_answer="The answer is A.")


class _Reply:
    def __init__(self, content: str) -> None:
        self.content = content

    def chat(self, *a, **kw):
        return AssistantMessage(content=self.content, tool_calls=[])


class _Down:
    def chat(self, *a, **kw):
        raise ConnectionError("proxy down")


@pytest.mark.parametrize(
    "llm",
    [_Down(), _Reply(""), _Reply("not json at all"), _Reply('{"score": "four"}')],
    ids=["llm-error", "empty-reply", "bad-json", "non-int-score"],
)
def test_failed_grading_gives_no_score(llm) -> None:
    score, reason, missing = grade_answer(llm, _q(), "a wrong answer")
    assert score is None
    assert "grading failed" in reason.lower()
    assert missing == []


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_failed_grades_are_left_out_of_the_session_totals() -> None:
    session = QuizSession(
        id="s",
        started_at=_now(),
        questions=[
            QuizQuestion(type="recall", question="q1", reference_answer="r", ai_score=4),
            QuizQuestion(
                type="recall",
                question="q2",
                reference_answer="r",
                user_answer="something",
                ai_score=None,
                grading_failed=True,
            ),
        ],
    )
    aggregate_score(session)
    assert session.n_questions == 2
    assert session.n_correct == 1
    assert session.session_score == 80  # 4/5 over the graded question only


def test_all_grades_failed_scores_zero_not_pass() -> None:
    session = QuizSession(
        id="s",
        started_at=_now(),
        questions=[
            QuizQuestion(
                type="recall",
                question="q",
                reference_answer="r",
                user_answer="x",
                grading_failed=True,
            )
        ],
    )
    aggregate_score(session)
    assert session.n_correct == 0
    assert session.session_score == 0


def test_grading_failed_flag_survives_save_and_load(tmp_path: Path) -> None:
    store = QuizStore(tmp_path)
    session = QuizSession(
        id="quiz-1",
        started_at=_now(),
        questions=[
            QuizQuestion(
                type="recall",
                question="q",
                reference_answer="r",
                user_answer="x",
                grading_failed=True,
            )
        ],
    )
    store.save(session)
    loaded = store.load("quiz-1")
    assert loaded is not None
    assert loaded.questions[0].grading_failed is True
    assert loaded.questions[0].ai_score is None


def test_answer_endpoint_reports_a_failed_grade_and_complete_excludes_it(tmp_path: Path) -> None:
    from knowlet.web.server import create_app

    vault = Vault(tmp_path)
    vault.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    cfg.llm.api_key = "stub"
    save_config(vault.root, cfg)
    quiz_json = (
        '{"questions": [{"type": "recall", "question": "Q1?", '
        '"reference_answer": "A1", "source_note_ids": []}]}'
    )

    class GenerateThenDown:
        def __init__(self) -> None:
            self.calls = 0

        def chat(self, messages, tools=None, max_tokens=None, temperature=None):
            self.calls += 1
            if self.calls == 1:
                return AssistantMessage(content=quiz_json, tool_calls=[])
            raise ConnectionError("proxy down")

    client = TestClient(create_app(vault, cfg))
    runtime = client.app.state.web_state.runtime_or_init()
    runtime.llm = GenerateThenDown()  # type: ignore[assignment]
    note = Note(id=new_id(), title="t", body="body")
    vault.write_note(note)
    runtime.index.upsert_note(note, chunk_size=64, chunk_overlap=16)

    qid = client.post("/api/quiz/start", json={"note_ids": [note.id], "n": 1}).json()["id"]
    r = client.post(f"/api/quiz/{qid}/answer", json={"question_index": 0, "user_answer": "wrong"})
    assert r.status_code == 200, r.text
    question = r.json()["questions"][0]
    assert question["ai_score"] is None
    assert question["grading_failed"] is True

    done = client.post(f"/api/quiz/{qid}/complete").json()
    assert done["n_correct"] == 0
    assert done["session_score"] == 0
