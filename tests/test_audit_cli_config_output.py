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
from knowlet.core.fsrs_wrap import initial_state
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


# --------------------------------------------------------------- CLI-5 Rich markup


def _bracket_notes(vault: Vault) -> tuple[Note, Note]:
    a = Note(id=new_id(), title=CRASHING, body="a", tags=["[x]"])
    b = Note(id=new_id(), title=SWALLOWED, body="b", tags=["[x]"])
    _write_and_index(vault, a)
    _write_and_index(vault, b)
    return a, b


def test_ls_and_tags_show_print_bracketed_titles_literally(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    _bracket_notes(vault)

    for argv in (["ls"], ["tags", "show", "[x]"], ["tags", "list"]):
        result = runner.invoke(app, argv)
        assert result.exit_code == 0, (argv, result.output, result.exception)
        if argv[-1] != "list":
            assert CRASHING in result.output
            assert SWALLOWED in result.output
        assert "[x]" in result.output


def test_notes_delete_confirm_prints_bracketed_title(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    a, _b = _bracket_notes(vault)

    result = runner.invoke(app, ["notes", "delete", a.id], input="n\n")

    assert result.exit_code == 0, (result.output, result.exception)
    assert CRASHING in result.output
    assert (vault.notes_dir / a.filename).exists()


def test_events_tail_prints_bracketed_payload(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    store = AuditEventStore(vault.root)
    try:
        store.append(
            AuditEvent(
                kind="note.created", entity_type="note", entity_id="x", payload={"t": "[/x]"}
            )
        )
    finally:
        store.close()

    result = runner.invoke(app, ["events", "tail"])

    assert result.exit_code == 0, (result.output, result.exception)
    assert "[/x]" in result.output


def test_capture_file_with_bracketed_heading(tmp_path, monkeypatch):
    _ready_vault(tmp_path, monkeypatch)
    src = tmp_path / "in.md"
    src.write_text(f"# {CRASHING}\n\nbody\n", encoding="utf-8")

    result = runner.invoke(app, ["capture", "file", str(src), "--kind", "reference"])

    assert result.exit_code == 0, (result.output, result.exception)
    assert CRASHING in result.output


def test_drafts_list_and_show_print_bracketed_title(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    draft = Draft(id=new_id(), title=SWALLOWED, body="b", source="[/src]")
    DraftStore(vault.drafts_dir).save(draft)

    for argv in (["drafts", "list"], ["drafts", "show", draft.id]):
        result = runner.invoke(app, argv)
        assert result.exit_code == 0, (argv, result.output, result.exception)
        assert SWALLOWED in result.output
        assert "[/src]" in result.output


def test_repl_tool_call_previews_print_arguments_literally(capsys):
    from knowlet.cli.chat_repl import _stream_turn_to_console

    events = [
        ToolCallEvent(name="search_notes", arguments={"query": "[/dev/null]"}),
        ToolResultEvent(name="search_notes", payload={"error": "bad [/q]"}),
        ErrorEvent(message="boom [/e]"),
        TurnDoneEvent(final_text=""),
    ]
    runtime = SimpleNamespace(session=SimpleNamespace(user_turn_stream=lambda _t: iter(events)))

    _stream_turn_to_console(runtime, "hi")

    out = capsys.readouterr()
    assert "[/dev/null]" in out.out
    assert "bad [/q]" in out.out
    assert "boom [/e]" in out.err


# --------------------------------------------------------------- discuss / check-note


class _FakeSession:
    def __init__(self, events: list[Any]) -> None:
        self.history: list[dict[str, str]] = []
        self._events = events

    def user_turn_stream(self, _text: str) -> Any:
        return iter(self._events)


def _fake_chat_runtime(vault: Vault, monkeypatch: pytest.MonkeyPatch, events: list[Any]) -> None:
    import knowlet.chat.bootstrap as bootstrap_mod
    import knowlet.chat.note_chat as note_chat_mod
    from tests.test_audit_cli import _open_index

    idx = _open_index(vault)
    runtime = SimpleNamespace(
        index=idx,
        vault=vault,
        session=SimpleNamespace(llm=None, registry=None, ctx=None),
        close=idx.close,
    )
    monkeypatch.setattr(bootstrap_mod, "bootstrap_chat", lambda *_a, **_k: (runtime, None))
    monkeypatch.setattr(note_chat_mod, "build_note_chat_session", lambda **_k: _FakeSession(events))


def test_discuss_accepts_ls_id_prefix_and_prints_tool_args_literally(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    note = Note(id=new_id(), title=CRASHING, body="body")
    _write_and_index(vault, note)
    _fake_chat_runtime(
        vault,
        monkeypatch,
        [
            ToolCallEvent(name="search_notes", arguments={"q": "[/dev/null]"}),
            ToolResultEvent(name="search_notes", payload={"error": "[/err]"}),
            TurnDoneEvent(final_text="done"),
        ],
    )

    result = runner.invoke(app, ["discuss", note.id[:8], "hello"])

    assert result.exit_code == 0, (result.output, result.exception)
    assert CRASHING in result.output
    assert "[/dev/null]" in result.output
    assert "[/err]" in result.output


def test_check_note_accepts_ls_id_prefix_and_prints_findings_literally(tmp_path, monkeypatch):
    import knowlet.chat.note_check as note_check_mod
    from knowlet.chat.note_check import CheckNoteFinding, CheckNoteReport

    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    note = Note(id=new_id(), title="Plain", body="body")
    _write_and_index(vault, note)
    _fake_chat_runtime(vault, monkeypatch, [])
    report = CheckNoteReport(
        summary="summary [/s]",
        findings=[
            CheckNoteFinding(
                severity="minor",
                paragraph=1,
                quote="[/q]",
                finding="[/f]",
                why="[/w]",
                suggestion="[/sg]",
                fix_instruction="[/fi]",
            )
        ],
    )
    monkeypatch.setattr(note_check_mod, "check_note", lambda **_k: report)

    result = runner.invoke(app, ["check-note", note.id[:8]])

    assert result.exit_code == 0, (result.output, result.exception)
    for literal in ("summary [/s]", "[/q]", "[/f]", "[/w]", "[/sg]", "[/fi]"):
        assert literal in result.output


def test_discuss_ambiguous_id_prefix_lists_candidates(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    a = Note(id="01JDK3F2" + "A" * 18, title="Alpha", body="a")
    b = Note(id="01JDK3F2" + "B" * 18, title="Beta", body="b")
    _write_and_index(vault, a)
    _write_and_index(vault, b)
    _fake_chat_runtime(vault, monkeypatch, [TurnDoneEvent(final_text="x")])

    result = runner.invoke(app, ["discuss", "01JDK3F2", "hello"])

    assert result.exit_code == 2, result.output
    assert a.id in result.output and b.id in result.output


# --------------------------------------------------------------- DESK-2 sync --json


_REMOTE_NAMES = [
    "Notes [archive] with a really long name that keeps going past eighty columns",
    "Work [/dev/null] :fire: another quite long vault name with spaces in it",
    "  Spaced   out   [bold]vault[/bold]  ",
]


def test_sync_vaults_json_parses_when_piped(tmp_path, monkeypatch):
    import knowlet.cli.sync as sync_cli
    import knowlet.core.sync as sync_pkg
    import knowlet.core.sync.drive_client as drive_client_mod
    import knowlet.core.sync.vault_registry as registry_mod
    from knowlet.core.sync.vault_registry import RemoteVaultSummary

    _ready_vault(tmp_path, monkeypatch)
    # CliRunner's stdout is not a TTY; pin the width Rich falls back to for
    # pipes so a developer terminal on stdin can't widen it.
    monkeypatch.setenv("COLUMNS", "80")
    remote = [
        RemoteVaultSummary(
            vault_id=f"vault-{i}-" + "x" * 40,
            name=name,
            updated_at="2026-12-01T00:00:00Z",
            last_device_label="MacBook [Pro]",
            item_count=i,
            source="registry",
        )
        for i, name in enumerate(_REMOTE_NAMES)
    ]
    monkeypatch.setattr(sync_cli, "_load_and_verify_creds", lambda _p: object())
    monkeypatch.setattr(sync_pkg, "require_google_libs", lambda: None)
    monkeypatch.setattr(
        drive_client_mod,
        "DriveClient",
        lambda _c: SimpleNamespace(service=lambda: object()),
    )
    monkeypatch.setattr(registry_mod, "list_remote_vaults", lambda _s: remote)

    result = runner.invoke(app, ["sync", "vaults", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert [v["name"] for v in payload] == _REMOTE_NAMES
    assert payload[0]["last_device_label"] == "MacBook [Pro]"


def test_sync_restore_vault_json_parses_when_piped(tmp_path, monkeypatch):
    import knowlet.cli.sync as sync_cli
    import knowlet.core.sync as sync_pkg
    import knowlet.core.sync.drive_client as drive_client_mod
    import knowlet.core.sync.restore as restore_mod
    import knowlet.core.sync.vault_registry as registry_mod
    from knowlet.core.sync.credentials import SyncCredentials
    from knowlet.core.sync.restore import RestoreVaultReport

    _ready_vault(tmp_path / "account", monkeypatch)
    monkeypatch.setenv("COLUMNS", "80")
    creds = SyncCredentials(token={"scopes": ["https://www.googleapis.com/auth/drive.file"]})
    monkeypatch.setattr(sync_cli, "_load_and_verify_creds", lambda _p: creds)
    monkeypatch.setattr(sync_pkg, "require_google_libs", lambda: None)
    monkeypatch.setattr(
        drive_client_mod, "DriveClient", lambda _c: SimpleNamespace(service=lambda: object())
    )
    monkeypatch.setattr(
        restore_mod,
        "restore_vault_from_drive",
        lambda _s, *, vault_root: RestoreVaultReport(materialized_count=3, skipped_count=1),
    )
    monkeypatch.setattr(registry_mod, "publish_vault_to_registry", lambda _s, *, vault_root: None)
    dest = tmp_path / "Restored [archive] vault with a long name that wraps past eighty"

    result = runner.invoke(
        app,
        ["sync", "restore-vault", "--remote-vault-id", "vault-1", "--to", str(dest), "--json"],
    )

    assert result.exit_code == 0, (result.output, result.exception)
    payload = json.loads(result.stdout)
    assert payload["path"] == str(dest.resolve())
    assert payload["materialized_count"] == 3


# --------------------------------------------------------------- CLI-7 migrate-filenames


def test_migrate_filenames_leaves_hand_named_files_alone(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    vault.notes_dir.mkdir(parents=True, exist_ok=True)
    hand = vault.notes_dir / "Call with Alice.md"
    hand.write_text("Agenda: budget\n", encoding="utf-8")
    no_id = vault.notes_dir / "Obsidian note.md"
    no_id.write_text("---\ntitle: Obsidian note\n---\nbody\n", encoding="utf-8")
    legacy = Note(id=new_id(), title="Legacy", body="old")
    legacy_path = vault.notes_dir / f"{legacy.id}-legacy.md"
    legacy_path.write_text(legacy.to_markdown(), encoding="utf-8")

    result = runner.invoke(app, ["vault", "migrate-filenames"])

    assert result.exit_code == 0, result.output
    assert hand.read_text(encoding="utf-8") == "Agenda: budget\n"
    assert no_id.exists()
    assert (vault.notes_dir / f"{legacy.id}.md").exists()
    assert not legacy_path.exists()
    assert sorted(p.name for p in vault.notes_dir.glob("*.md")) == sorted(
        ["Call with Alice.md", "Obsidian note.md", f"{legacy.id}.md"]
    )


# --------------------------------------------------------------- CLI-9 notes delete / purge


def test_notes_delete_finds_note_moved_outside_knowlet(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    note = Note(id=new_id(), title="Moved", body="m")
    old = _write_and_index(vault, note, folder="a")
    (vault.notes_dir / "b").mkdir()
    moved = vault.notes_dir / "b" / old.name
    old.rename(moved)

    result = runner.invoke(app, ["notes", "delete", note.id, "-y"])

    assert result.exit_code == 0, (result.output, result.exception)
    assert not moved.exists()
    assert any(vault.trash_dir.glob("*.md"))
    assert _index_meta(vault, note.id) is None


def test_notes_delete_missing_file_still_drops_index_row_and_marks_sync(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    note = Note(id=new_id(), title="Gone", body="g")
    path = _write_and_index(vault, note)
    _seed_synced_row(vault, note.id)
    path.unlink()

    result = runner.invoke(app, ["notes", "delete", note.id, "-y"])

    assert result.exit_code == 0, (result.output, result.exception)
    assert _index_meta(vault, note.id) is None
    row = _row(vault, note.id)
    assert row is not None and row.delete_intent == "soft"


def test_notes_purge_upgrades_drive_delete_to_hard(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    note = Note(id=new_id(), title="Purge me", body="p")
    _write_and_index(vault, note)
    _seed_synced_row(vault, note.id)
    assert runner.invoke(app, ["notes", "delete", note.id, "-y"]).exit_code == 0
    trashed = next(vault.trash_dir.glob("*.md"))

    result = runner.invoke(app, ["notes", "purge", trashed.name, "-y"])

    assert result.exit_code == 0, result.output
    row = _row(vault, note.id)
    assert row is not None and row.delete_intent == "hard"


# --------------------------------------------------------------- CLI-10 malformed cards


def test_malformed_card_files_are_skipped(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    store = CardStore(vault.cards_dir)
    good = Card(front="What is FSRS?", back="A scheduler", fsrs_state=initial_state())
    store.save(good)
    (vault.cards_dir / "binary.json").write_bytes(b"\xff\xfe\x00garbage")
    (vault.cards_dir / "list.json").write_text("[]", encoding="utf-8")
    (vault.cards_dir / "baddue.json").write_text(
        json.dumps({"id": "baddue", "front": "f", "fsrs_state": {"due": "not a date"}}),
        encoding="utf-8",
    )

    assert [c.id for c in store.list_cards() if c.id != "baddue"] == [good.id]
    assert [c.id for c in store.list_due()] == [good.id]
    result = runner.invoke(app, ["cards", "due"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "What is FSRS?" in result.output


# --------------------------------------------------------------- CLI-11 $EDITOR with args


def _editor_cmd(tmp_path: Path) -> str:
    script = tmp_path / "fake_editor.py"
    script.write_text(
        "import sys\n"
        "assert sys.argv[1] == '--wait', sys.argv\n"
        "with open(sys.argv[2], 'a', encoding='utf-8') as f:\n"
        "    f.write('\\nEDITED\\n')\n",
        encoding="utf-8",
    )
    return f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} --wait"


def test_editor_with_arguments_runs_for_every_edit_command(tmp_path, monkeypatch):
    from knowlet.chat.sediment import Draft as SedimentDraft
    from knowlet.chat.sediment import open_in_editor
    from knowlet.core.mining.task import MiningTask, Schedule, SourceSpec
    from knowlet.core.mining.task_store import TaskStore

    vault, _cfg = _ready_vault(tmp_path / "v", monkeypatch)
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setenv("EDITOR", _editor_cmd(tmp_path))

    draft = Draft(id=new_id(), title="D", body="body")
    DraftStore(vault.drafts_dir).save(draft)
    result = runner.invoke(app, ["drafts", "edit", draft.id])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "EDITED" in next(vault.drafts_dir.glob("*.md")).read_text(encoding="utf-8")

    task = MiningTask(
        name="t",
        schedule=Schedule(every="1d"),
        sources=[SourceSpec(type="rss", url="https://example.com/feed")],
        prompt="p",
    )
    task_path = TaskStore(vault.tasks_dir).save(task)
    result = runner.invoke(app, ["mining", "edit", task.id])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "EDITED" in task_path.read_text(encoding="utf-8")

    result = runner.invoke(app, ["user", "edit"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "EDITED" in vault.profile_path.read_text(encoding="utf-8")

    edited = open_in_editor(SedimentDraft(title="S", tags=[], body="body"))
    assert "EDITED" in edited.body


# --------------------------------------------------------------- CLI-12 digest / import


def test_digest_run_unknown_id_exits_nonzero(tmp_path, monkeypatch):
    _ready_vault(tmp_path, monkeypatch)

    result = runner.invoke(app, ["digest", "run", "nosuchsource"])

    assert result.exit_code != 0, result.output


def test_digest_run_exits_nonzero_when_sources_fail(tmp_path, monkeypatch):
    import knowlet.cli.digest as digest_cli
    from knowlet.core.digest_pull import DigestPullReport
    from knowlet.core.digest_sources import DigestSource, DigestSourceStore

    vault, _cfg = _ready_vault(tmp_path, monkeypatch)
    source = DigestSource(name="feed", kind="rss", url="https://example.com/feed")
    DigestSourceStore(vault.digest_sources_dir).save(source)

    def _failing_pull(**_kwargs: Any) -> DigestPullReport:
        return DigestPullReport(
            started_at="s",
            finished_at="f",
            source_ids=[source.id],
            errors=["feed: fetch failed [/x]"],
        )

    monkeypatch.setattr(digest_cli, "pull_digest_sources", _failing_pull)

    for argv in (["digest", "run"], ["digest", "run", source.id]):
        result = runner.invoke(app, argv)
        assert result.exit_code == 1, (argv, result.output, result.exception)
        assert "fetch failed [/x]" in result.output


def test_vault_import_restore_hint_and_truncated_zip(tmp_path, monkeypatch):
    vault, _cfg = _ready_vault(tmp_path / "src", monkeypatch)
    _write_and_index(vault, Note(id=new_id(), title="Exported", body="e"))
    archive = tmp_path / "export.zip"
    assert runner.invoke(app, ["vault", "export", str(archive)]).exit_code == 0
    with zipfile.ZipFile(archive) as zf:
        assert "MANIFEST.json" in zf.namelist()

    result = runner.invoke(
        app, ["vault", "import", str(archive), "--target", str(tmp_path / "dst")]
    )
    assert result.exit_code == 0, (result.output, result.exception)
    flat = "".join(result.output.split())
    assert "--vault" not in flat
    assert "KNOWLET_VAULT=" in flat

    truncated = tmp_path / "truncated.zip"
    truncated.write_bytes(archive.read_bytes()[: archive.stat().st_size // 2])
    result = runner.invoke(app, ["vault", "import", str(truncated)])
    assert result.exit_code == 2, (result.output, result.exception)
    _no_traceback(result)
    assert "zip" in result.output.lower()
