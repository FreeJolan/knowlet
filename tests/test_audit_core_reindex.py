"""Regression tests for the 2026-12 core vault / reindex audit findings.

Each test fails against the pre-fix code: the startup reindex
rewriting id-less notes wholesale without a backup (CORE-5) and
corrupted notes being deleted + re-added on every reindex (CORE-6).
"""

from __future__ import annotations

import os
from pathlib import Path

from knowlet.chat.bootstrap import bootstrap_chat
from knowlet.config import KnowletConfig, save_config
from knowlet.core.backups import BackupStore
from knowlet.core.embedding import DummyBackend
from knowlet.core.index import Index, reindex_vault
from knowlet.core.note import Note
from knowlet.core.vault import Vault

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


def _reindex(v: Vault) -> tuple[int, int, int]:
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
    changed, deleted, _unchanged = _reindex(v)

    assert (changed, deleted) == (0, 0)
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
