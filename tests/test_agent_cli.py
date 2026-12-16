"""ADR-0030 — the CLI as an interface for external agents.

One test (or a small group) per path in docs/design/agent-cli.md. Every
command here runs end to end through the real Typer app against a temp
vault and asserts both the JSON contract (stdout = one document, errors
= JSON on stderr + non-zero exit) and the on-disk / index state.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import frontmatter
import pytest
from typer.testing import CliRunner

from knowlet.cli.main import app
from knowlet.config import KnowletConfig, save_config
from knowlet.core.audit_log import AuditEventStore
from knowlet.core.backups import BackupStore
from knowlet.core.vault import Vault

runner = CliRunner()


# ------------------------------------------------------------------ helpers


def _make_vault(root: Path) -> Vault:
    vault = Vault(root, audit_log=AuditEventStore(root), backups=BackupStore(root))
    vault.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    save_config(vault.root, cfg, sync_snapshot=False)
    return vault


@pytest.fixture
def vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Vault:
    v = _make_vault(tmp_path / "vault")
    monkeypatch.setenv("KNOWLET_VAULT", str(v.root))
    return v


def _run(*argv: str, stdin: str | None = None) -> Any:
    result = runner.invoke(app, list(argv), input=stdin)
    return result


def _ok(*argv: str, stdin: str | None = None) -> Any:
    """Run a --json command that must succeed; return the parsed stdout."""
    result = _run(*argv, stdin=stdin)
    assert result.exit_code == 0, (
        f"knowlet {' '.join(argv)} → exit {result.exit_code}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
    return json.loads(result.stdout)


def _err(*argv: str, code: int, stdin: str | None = None) -> dict[str, Any]:
    """Run a --json command that must fail; return the error object."""
    result = _run(*argv, stdin=stdin)
    assert result.exit_code == code, (
        f"knowlet {' '.join(argv)} → exit {result.exit_code} (want {code})\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
    assert result.stdout.strip() == "", "errors must not write to stdout"
    payload = json.loads(result.stderr)
    assert set(payload) == {"error"}
    return payload["error"]


def _new(title: str, body: str = "", *extra: str) -> dict[str, Any]:
    return _ok("notes", "new", "--title", title, "--body", body, *extra, "--json")


def _meta(path: str | Path) -> dict[str, Any]:
    return dict(frontmatter.load(str(path)).metadata)


def _events(vault: Vault) -> list[Any]:
    store = AuditEventStore(vault.root)
    try:
        return store.tail(50)
    finally:
        store.close()


# ------------------------------------------------------------------ P1 vault


def test_p1_vault_current_reports_env_source(vault: Vault) -> None:
    out = _ok("vault", "current", "--json")
    assert out["path"] == str(vault.root)
    assert out["source"] == "env"


def test_p1_falls_back_to_desktop_recent_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = _make_vault(tmp_path / "desktop-vault")
    recent = tmp_path / "recent-vaults.json"
    recent.write_text(
        json.dumps({"version": 1, "vaults": [str(tmp_path / "gone"), str(v.root)]}),
        encoding="utf-8",
    )
    monkeypatch.delenv("KNOWLET_VAULT", raising=False)
    monkeypatch.setenv("KNOWLET_DESKTOP_RECENT_VAULTS", str(recent))
    elsewhere = tmp_path / "some-project"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    out = _ok("vault", "current", "--json")
    assert out["path"] == str(v.root)
    assert out["source"] == "desktop"

    created = _new("found via desktop")
    assert Path(created["path"]).is_relative_to(v.root)


def test_p1_no_vault_anywhere_is_a_json_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KNOWLET_VAULT", raising=False)
    monkeypatch.chdir(tmp_path)
    err = _err("search", "anything", "--json", code=2)
    assert err["code"] == "vault_not_found"
    assert err["hint"]


# ------------------------------------------------------------------ P2 search


def test_p2_search_returns_full_ids(vault: Vault) -> None:
    hit = _new(
        "Kubernetes rollout notes", "canary deployments with argo rollouts", "--folder", "ops"
    )
    _new("Unrelated", "sourdough starter hydration")

    out = _ok("search", "canary deployments", "--json")
    assert out[0]["id"] == hit["id"]
    assert out[0]["title"] == "Kubernetes rollout notes"
    assert out[0]["folder"] == "ops"
    assert set(out[0]) == {"id", "title", "folder", "snippet", "score"}


def test_p2_search_empty_query_is_invalid(vault: Vault) -> None:
    err = _err("search", "   ", "--json", code=1)
    assert err["code"] == "invalid_input"


def test_p2_search_without_hits_is_empty_list(vault: Vault) -> None:
    _new("Something", "about cats")
    assert _ok("search", "zzzqqq-nothing", "--json") == []


# ------------------------------------------------------------------ P3 read


def test_p3_show_by_full_id_and_prefix(vault: Vault) -> None:
    created = _new("Reading list", "- Designing Data-Intensive Applications")
    by_id = _ok("notes", "show", created["id"], "--json")
    assert by_id["body"].strip() == "- Designing Data-Intensive Applications"
    assert by_id["title"] == "Reading list"
    by_prefix = _ok("notes", "show", created["id"][:12], "--json")
    assert by_prefix["id"] == created["id"]


def test_p3_show_unknown_id(vault: Vault) -> None:
    err = _err("notes", "show", "01ZZZZZZZZZZZZZZZZZZZZZZZZ", "--json", code=1)
    assert err["code"] == "not_found"


def test_p3_show_ambiguous_prefix_lists_candidates(vault: Vault) -> None:
    a = _new("first")
    b = _new("second")
    common = ""
    for x, y in zip(a["id"], b["id"], strict=True):
        if x != y:
            break
        common += x
    err = _err("notes", "show", common, "--json", code=2)
    assert err["code"] == "ambiguous_id"
    assert {c["id"] for c in err["candidates"]} >= {a["id"], b["id"]}


# ------------------------------------------------------------------ P4 create


def test_p4_new_from_stdin_marks_agent_origin(vault: Vault) -> None:
    out = _ok(
        "notes",
        "new",
        "--title",
        "Meeting summary",
        "--body-file",
        "-",
        "--folder",
        "inbox/agent",
        "--tag",
        "meeting",
        "--agent",
        "claude-code",
        "--json",
        stdin="Decided to ship on Friday. #release\n",
    )
    assert out["folder"] == "inbox/agent"
    assert out["origin"] == {"kind": "ai-drafted", "agent": "claude-code"}
    assert set(out["tags"]) == {"meeting", "release"}

    meta = _meta(out["path"])
    assert meta["_origin"] == "ai-drafted"
    assert meta["_origin_agent"] == "claude-code"

    # Indexed immediately: searchable without a reindex.
    assert _ok("search", "ship on Friday", "--json")[0]["id"] == out["id"]

    created = [e for e in _events(vault) if e.kind == "note.created"]
    assert created[-1].actor == "llm"
    assert created[-1].payload["agent"] == "claude-code"


def test_p4_agent_is_auto_detected_from_claude_code_env(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    out = _new("auto detected")
    assert out["origin"] == {"kind": "ai-drafted", "agent": "claude-code"}


def test_p4_knowlet_agent_env_wins_over_auto_detection(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("KNOWLET_AGENT", "codex")
    assert _new("from env")["origin"]["agent"] == "codex"


def test_p4_new_by_a_person_has_no_origin(vault: Vault) -> None:
    out = _new("typed by hand", "hello")
    assert out["origin"] is None
    assert "_origin" not in _meta(out["path"])
    created = [e for e in _events(vault) if e.kind == "note.created"]
    assert created[-1].actor == "user"


def test_p4_invalid_input_writes_nothing(vault: Vault) -> None:
    err = _err("notes", "new", "--title", "  ", "--json", code=1)
    assert err["code"] == "invalid_input"
    err = _err("notes", "new", "--title", "x", "--folder", "../escape", "--json", code=1)
    assert err["code"] == "invalid_input"
    assert list(vault.notes_dir.rglob("*.md")) == []
    assert not (vault.root.parent / "escape").exists()


# ------------------------------------------------------------------ P5 update


def test_p5_append_keeps_existing_body(vault: Vault) -> None:
    note = _new("Weekly log", "Monday: planning")
    out = _ok(
        "notes",
        "update",
        note["id"],
        "--append-file",
        "-",
        "--agent",
        "claude-code",
        "--json",
        stdin="Tuesday: shipped the CLI\n",
    )
    assert out["body"] == "Monday: planning\n\nTuesday: shipped the CLI\n"
    assert out["origin"] == {"kind": "ai-revised", "agent": "claude-code"}


def test_p5_replace_body_backs_up_previous_version(vault: Vault) -> None:
    note = _new("Draft plan", "v1 body")
    _ok("notes", "update", note["id"], "--body", "v2 body", "--title", "Plan", "--json")
    shown = _ok("notes", "show", note["id"], "--json")
    assert shown["title"] == "Plan"
    assert shown["body"].strip() == "v2 body"
    backups = list((vault.root / ".knowlet" / "backups").rglob(f"{note['id']}*"))
    assert any("v1 body" in p.read_text(encoding="utf-8") for p in backups)


def test_p5_stale_base_is_a_conflict_and_writes_nothing(vault: Vault) -> None:
    note = _new("Shared note", "original")
    err = _err(
        "notes",
        "update",
        note["id"],
        "--body",
        "clobber",
        "--base-updated-at",
        "2000-01-01T00:00:00Z",
        "--json",
        code=1,
    )
    assert err["code"] == "conflict"
    assert _ok("notes", "show", note["id"], "--json")["body"].strip() == "original"


def test_p5_matching_base_is_accepted(vault: Vault) -> None:
    note = _new("Shared note", "original")
    out = _ok(
        "notes",
        "update",
        note["id"],
        "--body",
        "edited",
        "--base-updated-at",
        note["updated_at"],
        "--json",
    )
    assert out["body"].strip() == "edited"


def test_p5_agent_draft_stays_drafted_and_person_edit_clears_origin(vault: Vault) -> None:
    note = _new("Agent note", "first", "--agent", "claude-code")
    out = _ok("notes", "update", note["id"], "--append", "more", "--agent", "codex", "--json")
    assert out["origin"] == {"kind": "ai-drafted", "agent": "codex"}

    out = _ok("notes", "update", note["id"], "--body", "rewritten by me", "--json")
    assert out["origin"] is None
    meta = _meta(out["path"])
    assert "_origin" not in meta
    assert "_origin_agent" not in meta


def test_p5_tag_edits(vault: Vault) -> None:
    note = _new("Tagged", "body", "--tag", "a", "--tag", "b")
    out = _ok("notes", "update", note["id"], "--add-tag", "c", "--remove-tag", "a", "--json")
    assert out["tags"] == ["b", "c"]
    out = _ok("notes", "update", note["id"], "--tag", "only", "--json")
    assert out["tags"] == ["only"]


def test_p5_body_and_append_are_mutually_exclusive(vault: Vault) -> None:
    note = _new("x", "y")
    err = _err("notes", "update", note["id"], "--body", "a", "--append", "b", "--json", code=1)
    assert err["code"] == "invalid_input"


# ------------------------------------------------------------------ P6 browse


def test_p6_ls_json_full_ids_and_folder_filter(vault: Vault) -> None:
    a = _new("in root")
    b = _new("in projects", "", "--folder", "projects")
    rows = _ok("ls", "--json", "--all")
    assert {r["id"] for r in rows} == {a["id"], b["id"]}
    only = _ok("ls", "--json", "--folder", "projects")
    assert [r["id"] for r in only] == [b["id"]]
    assert only[0]["folder"] == "projects"


def test_p6_ls_unknown_folder(vault: Vault) -> None:
    err = _err("ls", "--json", "--folder", "nope", code=1)
    assert err["code"] == "not_found"


def test_p6_folders(vault: Vault) -> None:
    _new("n1", "", "--folder", "projects/knowlet")
    _new("n2", "", "--folder", "projects/knowlet")
    _ok("notes", "mkdir", "empty-one", "--json")
    rows = {r["path"]: r["note_count"] for r in _ok("notes", "folders", "--json")}
    assert rows == {"empty-one": 0, "projects": 0, "projects/knowlet": 2}


def test_p6_tags_and_backlinks(vault: Vault) -> None:
    target = _new("Target note", "", "--tag", "topic")
    _new("Linker", "see [[Target note]] for details", "--tag", "topic")
    tags = _ok("tags", "list", "--json")
    assert {"tag": "topic", "count": 2} in tags
    tagged = _ok("tags", "show", "topic", "--json")
    assert {r["title"] for r in tagged} == {"Target note", "Linker"}
    assert _ok("tags", "show", "missing-tag", "--json") == []
    links = _ok("notes", "backlinks", target["id"], "--json")
    assert links[0]["source_title"] == "Linker"
    assert "[[Target note]]" in links[0]["sentence"]


# ------------------------------------------------------------------ P7 organize


def test_p7_delete_requires_yes_when_not_interactive(vault: Vault) -> None:
    note = _new("keep me")
    err = _err("notes", "delete", note["id"], "--json", code=1)
    assert err["code"] == "confirmation_required"
    assert Path(note["path"]).exists()


def test_p7_delete_restore_round_trip_is_searchable(vault: Vault) -> None:
    note = _new("Round trip", "unique-token-xyzzy")
    out = _ok("notes", "delete", note["id"], "--yes", "--json")
    assert out["id"] == note["id"]
    assert not Path(note["path"]).exists()
    trash = _ok("notes", "trash", "--json")
    assert trash[0]["id"] == note["id"]
    assert _ok("search", "unique-token-xyzzy", "--json") == []

    restored = _ok("notes", "restore", trash[0]["name"], "--json")
    assert restored["id"] == note["id"]
    assert Path(restored["path"]).exists()
    # Restore re-indexes: searchable again without `knowlet reindex`.
    assert _ok("search", "unique-token-xyzzy", "--json")[0]["id"] == note["id"]


def test_p7_move_and_folder_ops(vault: Vault) -> None:
    note = _new("Movable")
    moved = _ok("notes", "mv", note["id"], "archive/2026", "--json")
    assert moved["folder"] == "archive/2026"
    assert _ok("notes", "show", note["id"], "--json")["folder"] == "archive/2026"

    renamed = _ok("notes", "rnfolder", "archive", "old", "--json")
    assert renamed["path"] == "old"
    assert renamed["moved_note_ids"] == [note["id"]]
    assert _ok("notes", "show", note["id"], "--json")["folder"] == "old/2026"

    gone = _ok("notes", "rmfolder", "old", "--yes", "--json")
    assert gone["trashed_note_ids"] == [note["id"]]


def test_p7_folder_ops_are_audited(vault: Vault) -> None:
    note = _new("Movable")
    _ok("notes", "mkdir", "a", "--json")
    _ok("notes", "mv", note["id"], "a", "--json")
    kinds = [e.kind for e in _events(vault)]
    assert "folder.created" in kinds
    assert "note.moved" in kinds


# ------------------------------------------------------------------ P8 drafts


def test_p8_draft_new_list_commit(vault: Vault) -> None:
    draft = _ok(
        "drafts",
        "new",
        "--title",
        "Later",
        "--body-file",
        "-",
        "--json",
        stdin="save this for later review",
    )
    listed = _ok("drafts", "list", "--json")
    assert [d["id"] for d in listed] == [draft["id"]]
    shown = _ok("drafts", "show", draft["id"], "--json")
    assert shown["body"] == "save this for later review"

    committed = _ok("drafts", "commit", draft["id"], "--agent", "claude-code", "--json")
    assert committed["draft_id"] == draft["id"]
    note = _ok("notes", "show", committed["note_id"], "--json")
    assert note["origin"] == {"kind": "ai-drafted", "agent": "claude-code"}
    assert _ok("drafts", "list", "--json") == []


def test_p8_draft_reject_is_recoverable(vault: Vault) -> None:
    draft = _ok("drafts", "new", "--title", "Nope", "--body", "x", "--json")
    out = _ok("drafts", "reject", draft["id"], "--json")
    assert Path(out["archived_to"]).exists()
    assert _ok("drafts", "list", "--json") == []


# ------------------------------------------------------------------ P9 cards


def test_p9_cards_new_due_rate(vault: Vault) -> None:
    card = _ok("cards", "new", "--front", "Q?", "--back", "A.", "--json")
    due = _ok("cards", "due", "--json")
    assert [c["id"] for c in due] == [card["id"]]
    rated = _ok("cards", "rate", card["id"], "good", "--json")
    assert rated["due"] > card["due"]
    assert _ok("cards", "due", "--json") == []
    assert _ok("cards", "show", card["id"][:10], "--json")["back"] == "A."


def test_p9_cards_rate_errors(vault: Vault) -> None:
    card = _ok("cards", "new", "--front", "Q?", "--back", "A.", "--json")
    assert _err("cards", "rate", "01ZZZZZZZZZZZZZZZZZZZZZZZZ", "good", "--json", code=1)[
        "code"
    ] == ("not_found")
    assert _err("cards", "rate", card["id"], "perfect", "--json", code=1)["code"] == (
        "invalid_input"
    )


# ------------------------------------------------------------------ P10 profile


def test_p10_user_profile_show_and_set(vault: Vault) -> None:
    assert _ok("user", "show", "--json")["exists"] is False
    out = _ok("user", "set", "--body-file", "-", "--json", stdin="I write Rust and Python.\n")
    assert out["exists"] is True
    assert "Rust" in out["body"]
    assert "Rust" in _ok("user", "show", "--json")["body"]


# ------------------------------------------------------------------ human mode


def test_human_output_still_works(vault: Vault) -> None:
    note = _new("Plain output", "body text here")
    result = _run("notes", "show", note["id"])
    assert result.exit_code == 0
    assert "Plain output" in result.stdout
    assert "body text here" in result.stdout
    result = _run("search", "body text")
    assert result.exit_code == 0
    assert note["id"] in result.stdout


# ------------------------------------------------------------------ app backend


def test_web_backend_always_acts_as_the_user(vault: Vault, monkeypatch: pytest.MonkeyPatch) -> None:
    """`knowlet web` is the app's backend: edits made in the app are the
    user's, even when the server was started from inside an agent."""
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("KNOWLET_AGENT", "codex")
    seen: dict[str, Any] = {}

    class _Stop(Exception):
        pass

    def fake_create_app(v: Vault, _cfg: Any) -> Any:
        seen["agent"] = v.agent
        raise _Stop

    monkeypatch.setattr("knowlet.web.server.create_app", fake_create_app)
    result = runner.invoke(app, ["web", "--port", "0"])
    assert isinstance(result.exception, _Stop), result.output
    assert seen["agent"] is None


def test_p3_note_moved_outside_knowlet_is_found_by_id(vault: Vault) -> None:
    """A vault that was copied or moved keeps old absolute paths in its
    index until the next reindex; a file moved in Finder leaves a stale
    row. Reading / editing by id must still work, inside this vault only."""
    note = _new("Wandering note", "still here")
    moved_dir = vault.notes_dir / "moved-in-finder"
    moved_dir.mkdir()
    Path(note["path"]).rename(moved_dir / Path(note["path"]).name)

    shown = _ok("notes", "show", note["id"], "--json")
    assert shown["folder"] == "moved-in-finder"
    out = _ok("notes", "update", note["id"], "--append", "more", "--json")
    assert Path(out["path"]).parent == moved_dir


def test_p3_stale_absolute_index_path_never_leaves_the_vault(vault: Vault, tmp_path: Path) -> None:
    note = _new("Copied vault note", "copy body")
    # As if the index came from the original vault at another location.
    original = tmp_path / "original-vault" / "notes" / Path(note["path"]).name
    original.parent.mkdir(parents=True)
    original.write_text("ORIGINAL — must not be touched", encoding="utf-8")
    from knowlet.core.embedding import make_backend
    from knowlet.core.index import Index

    idx = Index(vault.db_path, make_backend("dummy", "dummy", 32))
    idx.connect()
    try:
        idx.update_note_path(note["id"], str(original))
    finally:
        idx.close()

    out = _ok("notes", "update", note["id"], "--append", "agent text", "--json")
    assert Path(out["path"]).is_relative_to(vault.root)
    assert "agent text" in out["body"]
    assert original.read_text(encoding="utf-8") == "ORIGINAL — must not be touched"


# ------------------------------------------------------------------ review fixes


def test_update_refuses_a_note_with_broken_frontmatter(vault: Vault) -> None:
    """Rewriting it would replace its title, tags and custom fields with
    defaults; the app shows a repair notice first, the CLI cannot."""
    path = vault.notes_dir / "01JBROKEN000000000000000000.md"
    original = "---\ntitle: Keep me\ntags: [keepme]\ncustom: [unclosed\n---\nbody\n"
    path.write_text(original, encoding="utf-8")
    assert _run("reindex").exit_code == 0
    note_id = _ok("ls", "--json", "--all")[0]["id"]
    shown = _ok("notes", "show", note_id, "--json")
    assert shown["frontmatter_status"] == "corrupted"
    err = _err("notes", "update", note_id, "--append", "x", "--json", code=1)
    assert err["code"] == "corrupted_frontmatter"
    assert path.read_text(encoding="utf-8") == original


def test_update_refuses_to_erase_a_body_with_empty_input(vault: Vault) -> None:
    note = _new("Precious", "do not lose me")
    err = _err("notes", "update", note["id"], "--body-file", "-", "--json", code=1, stdin="")
    assert err["code"] == "invalid_input"
    assert _ok("notes", "show", note["id"], "--json")["body"].strip() == "do not lose me"
    err = _err("notes", "update", note["id"], "--append-file", "-", "--json", code=1, stdin="\n")
    assert err["code"] == "invalid_input"
    out = _ok("notes", "update", note["id"], "--body", "", "--allow-empty", "--json")
    assert out["body"] == ""


def test_json_mode_reports_unexpected_errors_as_json(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    (vault.root / ".knowlet" / "config.toml").write_text("not = [valid toml", encoding="utf-8")
    err = _err("search", "anything", "--json", code=2)
    assert err["code"] == "config_error"


def test_json_mode_maps_a_crash_to_an_internal_error(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("kaboom")

    monkeypatch.setattr("knowlet.cli.main.search_notes", boom)
    err = _err("search", "anything", "--json", code=1)
    assert err["code"] == "internal"
    assert "kaboom" in err["message"]


def test_mv_finds_a_note_moved_outside_knowlet(vault: Vault) -> None:
    note = _new("Moved in Finder")
    elsewhere = vault.notes_dir / "finder"
    elsewhere.mkdir()
    Path(note["path"]).rename(elsewhere / Path(note["path"]).name)
    out = _ok("notes", "mv", note["id"], "sorted", "--json")
    assert out["folder"] == "sorted"


def test_user_set_backs_up_and_refuses_empty(vault: Vault) -> None:
    _ok("user", "set", "--body", "first version", "--json")
    err = _err("user", "set", "--body-file", "-", "--json", code=1, stdin="")
    assert err["code"] == "invalid_input"
    _ok("user", "set", "--body", "second version", "--json")
    backups = list((vault.root / ".knowlet" / "backups").rglob("*"))
    assert any(p.is_file() and "first version" in p.read_text(encoding="utf-8") for p in backups)


def test_desktop_vault_is_only_used_through_the_installed_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A developer's `uv run knowlet …` outside a vault must not reach the
    user's real vault; only the app-installed command opts in."""
    from knowlet.config import desktop_recent_vault

    monkeypatch.delenv("KNOWLET_DESKTOP_RECENT_VAULTS", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    real = _make_vault(tmp_path / "real-vault")
    app_dir = tmp_path / "Library" / "Application Support" / "com.meowjolan.knowlet"
    app_dir.mkdir(parents=True)
    (app_dir / "recent-vaults.json").write_text(
        json.dumps({"version": 1, "vaults": [str(real.root)]}), encoding="utf-8"
    )
    assert desktop_recent_vault() is None


def test_ambiguous_card_prefix_is_refused(vault: Vault) -> None:
    ids = [_ok("cards", "new", "--front", f"Q{i}", "--back", "A", "--json")["id"] for i in range(2)]
    common = ""
    for x, y in zip(ids[0], ids[1], strict=True):
        if x != y:
            break
        common += x
    err = _err("cards", "rate", common, "good", "--json", code=2)
    assert err["code"] == "ambiguous_id"


def test_invalid_input_exits_1_everywhere(vault: Vault) -> None:
    assert _err("notes", "mkdir", "../out", "--json", code=1)["code"] == "invalid_input"
    note = _new("x")
    assert _err("notes", "mv", note["id"], ".hidden", "--json", code=1)["code"] == "invalid_input"


# ------------------------------------------------------------------ event ordering


def _index_state_at_each_event(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, str, bool]]:
    """Record, for every audit event as it is appended, whether the index
    already knows that note. The app refreshes when it sees a new event
    and reads its file tree from the index: an event published before
    the index update leaves the app showing the old tree."""
    from knowlet.core.embedding import make_backend
    from knowlet.core.index import Index

    seen: list[tuple[str, str, bool]] = []
    real_append = AuditEventStore.append

    def spy(self: AuditEventStore, event: Any) -> Any:
        if event.entity_type == "note":
            idx = Index(vault.db_path, make_backend("dummy", "dummy", 32))
            idx.connect()
            try:
                meta = idx.get_note_meta(event.entity_id)
                in_index = meta is not None and Path(meta["path"]).exists()
            finally:
                idx.close()
            seen.append((event.kind, event.entity_id, in_index))
        return real_append(self, event)

    monkeypatch.setattr(AuditEventStore, "append", spy)
    return seen


def test_cli_writes_publish_events_after_the_index_is_updated(
    vault: Vault, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _index_state_at_each_event(vault, monkeypatch)
    note = _new("Ordered", "body")
    _ok("notes", "update", note["id"], "--append", "more", "--json")
    _ok("notes", "mv", note["id"], "elsewhere", "--json")
    deleted = _ok("notes", "delete", note["id"], "--yes", "--json")
    _ok("notes", "restore", deleted["trash_name"], "--json")
    by_kind = {kind: present for kind, _id, present in seen}
    assert by_kind["note.created"] is True
    assert by_kind["note.updated"] is True
    assert by_kind["note.moved"] is True
    assert by_kind["note.deleted"] is False
    assert by_kind["note.restored"] is True
