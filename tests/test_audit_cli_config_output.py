"""Regression tests for the 2026-12 audit findings in the CLI / config area:
config validation, unreadable config files, Rich markup in user text,
machine-readable JSON, and assorted CLI error paths."""

from __future__ import annotations

import json
import shlex
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from knowlet.cli.main import app
from knowlet.config import config_path, load_config, synced_config_snapshot_path
from knowlet.core.audit_log import AuditEvent, AuditEventStore
from knowlet.core.card import Card
from knowlet.core.card_store import CardStore
from knowlet.core.drafts import Draft, DraftStore
from knowlet.core.events import ErrorEvent, ToolCallEvent, ToolResultEvent, TurnDoneEvent
from knowlet.core.note import Note, new_id
from knowlet.core.vault import Vault
from tests.test_audit_cli import _index_meta, _ready_vault, _write_and_index
from tests.test_audit_coordinator_cli_sync import _row, _seed_synced_row

runner = CliRunner()

# Titles Rich used to choke on: a closing tag with no opener raises
# MarkupError; an opening tag silently swallows the text.
CRASHING = "Shell tricks [/dev/null]"
SWALLOWED = "[todo] read paper"


def _no_traceback(result: Any) -> None:
    assert result.exception is None or isinstance(result.exception, SystemExit), repr(
        result.exception
    )


# --------------------------------------------------------------- CLI-1 config set


def _config_bytes(vault: Vault) -> tuple[bytes, bytes | None]:
    snap = synced_config_snapshot_path(vault.root)
    return config_path(vault.root).read_bytes(), snap.read_bytes() if snap.exists() else None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("llm.temperature", "0,7"),
        ("llm.max_tokens", "lots"),
        ("embedding.backend", "sentence-transformers"),
        ("llm.model_dump", "x"),
    ],
)
def test_config_set_rejects_invalid_value_without_writing(tmp_path, monkeypatch, key, value):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    before = _config_bytes(vault)

    result = runner.invoke(app, ["config", "set", key, value])

    assert result.exit_code == 2, result.output
    _no_traceback(result)
    assert _config_bytes(vault) == before
    # The vault stays usable.
    assert runner.invoke(app, ["config", "show"]).exit_code == 0
    assert runner.invoke(app, ["ls"]).exit_code == 0


def test_config_set_coerces_against_declared_field_type(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)

    assert runner.invoke(app, ["config", "set", "llm.temperature", "0.7"]).exit_code == 0
    assert load_config(vault.root).llm.temperature == 0.7
    assert runner.invoke(app, ["config", "set", "llm.max_tokens", "2048"]).exit_code == 0
    assert load_config(vault.root).llm.max_tokens == 2048
    # An optional field can be cleared back to "provider default".
    assert runner.invoke(app, ["config", "set", "llm.temperature", "none"]).exit_code == 0
    assert load_config(vault.root).llm.temperature is None
    assert runner.invoke(app, ["ls"]).exit_code == 0


# --------------------------------------------------------------- CLI-8 unreadable config


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[llm\nmodel = 'x'\n", "line 1"),
        ("[llm]\ntemperature = '0,7'\n", "llm.temperature"),
    ],
)
def test_unreadable_config_gives_readable_error_not_traceback(tmp_path, monkeypatch, text, problem):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    config_path(vault.root).write_text(text, encoding="utf-8")

    for argv in (["ls"], ["config", "show"], ["web"]):
        result = runner.invoke(app, argv)
        assert result.exit_code == 2, (argv, result.output)
        _no_traceback(result)
        assert "config.toml" in result.output
        assert problem in result.output


def test_doctor_reports_unreadable_config_as_failed_check(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    config_path(vault.root).write_text("[llm\n", encoding="utf-8")

    result = runner.invoke(app, ["doctor", "--skip-llm", "--skip-embedding"])

    assert result.exit_code == 1, result.output
    _no_traceback(result)
    assert "config" in result.output
    assert "1 failure" in result.output
