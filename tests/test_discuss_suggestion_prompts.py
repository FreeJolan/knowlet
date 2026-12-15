"""The Discuss pane's suggestion chips send fixed prompts, one per UI
language (frontend i18n files). The backend routes a note-chat turn to the
edit-proposal tool by matching request markers, so each language's
"propose" prompt must route there and its "check" prompt must not."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from knowlet.chat.note_chat import wants_current_note_edit_proposal

I18N = Path(__file__).resolve().parent.parent / "frontend" / "src" / "i18n"


def _discuss_strings(language: str) -> dict[str, str]:
    data = json.loads((I18N / f"{language}.json").read_text(encoding="utf-8"))
    return data["discuss"]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_propose_suggestion_routes_to_an_edit_proposal(language: str) -> None:
    prompt = _discuss_strings(language)["suggestionProposePrompt"]
    assert wants_current_note_edit_proposal(prompt)


@pytest.mark.parametrize("language", ["en", "zh"])
def test_check_suggestion_stays_a_discussion(language: str) -> None:
    prompt = _discuss_strings(language)["suggestionCheckPrompt"]
    assert not wants_current_note_edit_proposal(prompt)
