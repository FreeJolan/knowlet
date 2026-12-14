"""Regression tests for the 2026-12 core vault / reindex audit findings.

Each test fails against the pre-fix code: the startup reindex
rewriting id-less notes wholesale without a backup (CORE-5) and
corrupted notes being deleted + re-added on every reindex (CORE-6),
unreadable notes being silently dropped from the index (CLI-6) and two
files with one id collapsing into one flip-flopping row (CORE-9).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from knowlet.chat.bootstrap import bootstrap_chat
from knowlet.cli.main import app
from knowlet.config import KnowletConfig, save_config
from knowlet.core.backups import BackupStore
from knowlet.core.embedding import DummyBackend
from knowlet.core.index import Index, ReindexResult, reindex_vault
from knowlet.core.note import Note, new_id
from knowlet.core.vault import Vault
from knowlet.web.server import create_app

_OLD_EPOCH = 1_600_000_000
_OLD_ISO = "2020-09-13T12:26:40Z"


def _mk_vault(tmp_path: Path) -> Vault:
    v = Vault(tmp_path, backups=BackupStore(tmp_path))
    v.init_layout()
    return v


def _cfg(v: Vault) -> KnowletConfig:
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    save_config(v.root, cfg)
    return cfg


def _note_backups(v: Vault, note_id: str) -> list[Path]:
    store = BackupStore(v.root)
    return [e.path for e in store.list_backups(entity_type="note", entity_id=note_id)]


# ------------------------------------------------------------------
# CORE-5 — giving an Obsidian note its missing id must only add the id
# (comments, key order and timestamps stay) and must take a backup.
# ------------------------------------------------------------------


def test_assigning_missing_id_only_adds_the_id(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    p = v.notes_dir / "reading.md"
    original = (
        "---\n"
        "# from my reading list\n"
        "title: Zeta\n"
        "aliases: [z]\n"
        "author: me  # inline comment\n"
        "created_at: '2021-03-04T05:06:07Z'\n"
        "updated_at: '2021-03-05T05:06:07Z'\n"
        "---\n"
        "body text\n"
    )
    p.write_text(original, encoding="utf-8")

    note = v.read_note(p)

    raw = p.read_text(encoding="utf-8")
    assert raw.replace(f"id: {note.id}\n", "", 1) == original
    assert note.updated_at == "2021-03-05T05:06:07Z"
    assert note.created_at == "2021-03-04T05:06:07Z"
    backups = _note_backups(v, note.id)
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == original


def test_assigning_missing_id_keeps_crlf_line_endings(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    p = v.notes_dir / "windows.md"
    p.write_bytes(b"---\r\ntitle: Win\r\n# note\r\n---\r\nbody\r\n")

    note = v.read_note(p)

    raw = p.read_bytes()
    assert raw.startswith(b"---\r\ntitle: Win\r\n# note\r\nid: ")
    assert raw.endswith(b"\r\n---\r\nbody\r\n")
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert Note.from_file(p).id == note.id


def test_unspliceable_frontmatter_still_gets_a_persisted_id(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    p = v.notes_dir / "flow.md"
    p.write_text("---\n{title: Flow, rating: 4}\n---\nbody\n", encoding="utf-8")

    note = v.read_note(p)

    again = Note.from_file(p)
    assert again.id == note.id
    assert again.title == "Flow"
    assert again.extra_meta == {"rating": 4}


def test_assigning_missing_id_pins_file_timestamps(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    p = v.notes_dir / "old.md"
    p.write_text("---\ntitle: Old\n---\nbody\n", encoding="utf-8")
    os.utime(p, (_OLD_EPOCH, _OLD_EPOCH))

    note = v.read_note(p)

    assert note.updated_at == _OLD_ISO
    # Persisted, so the rewrite's own (new) mtime doesn't leak in.
    assert Note.from_file(p).updated_at == _OLD_ISO
    assert "title: Old" in p.read_text(encoding="utf-8")


def test_materializing_frontmatter_keeps_file_mtime_as_updated_at(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    p = v.notes_dir / "plain.md"
    p.write_text("# Plain heading\n\nno frontmatter at all\n", encoding="utf-8")
    os.utime(p, (_OLD_EPOCH, _OLD_EPOCH))

    note = v.read_note(p)

    assert note.title == "Plain heading"
    assert note.updated_at == _OLD_ISO
    assert Note.from_file(p).updated_at == _OLD_ISO


def _reindex(v: Vault) -> ReindexResult:
    return reindex_vault(
        v.root,
        v.db_path,
        DummyBackend(dim=32),
        chunk_size=64,
        chunk_overlap=16,
        note_paths=list(v.iter_note_paths()),
        vault=v,
    )


def _indexed_ids(v: Vault) -> set[str]:
    idx = Index(v.db_path, DummyBackend(dim=32))
    try:
        idx.connect()
        return idx.known_note_ids()
    finally:
        idx.close()


# ------------------------------------------------------------------
# CORE-6 — a corrupted note with a plain filename keeps its index row
# across reindex runs instead of being deleted + re-added each time.
# ------------------------------------------------------------------


def test_reindex_keeps_corrupted_plain_named_note_stable(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    p = v.notes_dir / "meeting notes.md"
    p.write_text("---\ntitle: broken\nno closing marker\n", encoding="utf-8")

    _reindex(v)
    ids_first = _indexed_ids(v)
    result = _reindex(v)

    assert (result.changed, result.deleted) == (0, 0)
    assert _indexed_ids(v) == ids_first


def test_startup_reindex_backs_up_notes_it_assigns_ids_to(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    cfg = _cfg(v)
    p = v.notes_dir / "obsidian.md"
    p.write_text("---\ntitle: From Obsidian\n---\nbody\n", encoding="utf-8")

    runtime, _report = bootstrap_chat(v, cfg, require_llm=False)
    runtime.index.close()

    note_id = Note.from_file(p).id
    assert _note_backups(v, note_id), "bootstrap reindex rewrote the note without a backup"


# ------------------------------------------------------------------
# CLI-6 — reindex must report notes it can't read and keep their index
# rows, instead of silently dropping them from ls / search / tree.
# ------------------------------------------------------------------


def _seed_two_notes_and_break_one(v: Vault) -> tuple[Note, Path]:
    keep = Note(id=new_id(), title="fine", body="fine body")
    broken = Note(id=new_id(), title="broken", body="broken body")
    v.write_note(keep)
    broken_path = v.write_note(broken)
    _reindex(v)
    with broken_path.open("ab") as f:
        f.write(b"caf\xe9\n")  # one Latin-1 byte: no longer valid UTF-8
    return broken, broken_path


def test_reindex_reports_unreadable_note_and_keeps_its_row(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    broken, broken_path = _seed_two_notes_and_break_one(v)

    result = _reindex(v)

    assert result.deleted == 0
    assert [path for path, _reason in result.skipped] == [broken_path]
    assert broken.id in _indexed_ids(v), "index row of an unreadable note was deleted"


def test_cli_reindex_lists_skipped_notes_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = _mk_vault(tmp_path)
    _cfg(v)
    monkeypatch.setenv("KNOWLET_VAULT", str(v.root))
    broken, broken_path = _seed_two_notes_and_break_one(v)

    result = CliRunner().invoke(app, ["reindex"])

    assert result.exit_code == 1, result.output
    assert broken_path.name in result.output
    assert "0 removed" in result.output
    assert broken.id in _indexed_ids(v)


def test_web_reindex_returns_skipped_paths(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    cfg = _cfg(v)
    cfg.llm.api_key = "stub"
    _broken, broken_path = _seed_two_notes_and_break_one(v)
    web_app = create_app(v, cfg)
    web_app.state.web_state.runtime_or_init()

    body = TestClient(web_app).post("/api/system/reindex").json()

    assert body["deleted"] == 0
    assert body["skipped"] == [str(broken_path)]


# ------------------------------------------------------------------
# CORE-9 — two files with the same frontmatter id (Finder "Duplicate")
# must become two notes, not one index row that flips between files.
# ------------------------------------------------------------------


def _note_text(note_id: str, title: str, body: str) -> str:
    return (
        f"---\nid: {note_id}\ntitle: {title}\n# keep this comment\n"
        f"updated_at: '2021-01-01T00:00:00Z'\n---\n{body}\n"
    )


def test_reindex_gives_a_duplicated_note_file_its_own_id(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    nid = new_id()
    original = v.notes_dir / f"{nid}.md"
    copy = v.notes_dir / f"{nid} copy.md"
    original.write_text(_note_text(nid, "Original", "original body"), encoding="utf-8")
    copy_text = _note_text(nid, "Copy", "copy body")
    copy.write_text(copy_text, encoding="utf-8")

    result = _reindex(v)

    copy_id = Note.from_file(copy).id
    assert copy_id != nid
    assert Note.from_file(original).id == nid
    assert _indexed_ids(v) == {nid, copy_id}
    assert result.reassigned == [(copy, nid, copy_id)]
    # Only the id line changed, and the old bytes were backed up.
    assert copy.read_text(encoding="utf-8") == copy_text.replace(nid, copy_id)
    assert [p.read_text(encoding="utf-8") for p in _note_backups(v, copy_id)] == [copy_text]

    again = _reindex(v)
    assert (again.changed, again.deleted, again.reassigned) == (0, 0, [])


def test_reindex_keeps_the_id_on_the_file_already_indexed(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    nid = new_id()
    indexed = v.notes_dir / "zz-original.md"
    indexed.write_text(_note_text(nid, "Original", "original body"), encoding="utf-8")
    _reindex(v)
    # Sorts first and is not named after the id, but is the newcomer.
    newcomer = v.notes_dir / "aa-duplicate.md"
    newcomer.write_text(_note_text(nid, "Duplicate", "dup body"), encoding="utf-8")

    _reindex(v)

    assert Note.from_file(indexed).id == nid
    assert Note.from_file(newcomer).id != nid
    assert _indexed_ids(v) == {nid, Note.from_file(newcomer).id}


def test_cli_reindex_reports_reassigned_duplicates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = _mk_vault(tmp_path)
    _cfg(v)
    monkeypatch.setenv("KNOWLET_VAULT", str(v.root))
    nid = new_id()
    (v.notes_dir / f"{nid}.md").write_text(_note_text(nid, "A", "a"), encoding="utf-8")
    (v.notes_dir / f"{nid} copy.md").write_text(_note_text(nid, "B", "b"), encoding="utf-8")

    result = CliRunner().invoke(app, ["reindex"])

    assert result.exit_code == 0, result.output
    assert f"duplicated note {nid}" in result.output
