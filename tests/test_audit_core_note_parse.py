"""Regression tests for the 2026-12 core note-parsing audit findings.

Each test fails against the pre-fix code: BOM-prefixed files losing
their frontmatter (CORE-1), non-string YAML keys / list-shaped
``source`` breaking every save (CORE-4), notes without ``updated_at``
being unsavable from the editor (WEB-2) and corrupted notes getting a
new id on every read (CORE-6).
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from fastapi.testclient import TestClient

from knowlet.config import KnowletConfig, save_config
from knowlet.core.audit_log import AuditEventStore
from knowlet.core.backups import BackupStore
from knowlet.core.note import Note, is_safe_note_id, new_id
from knowlet.core.vault import Vault
from knowlet.web.server import create_app

_BOM = "\ufeff"


def _mk_vault(tmp_path: Path) -> Vault:
    v = Vault(tmp_path, backups=BackupStore(tmp_path))
    v.init_layout()
    return v


def _app(tmp_path: Path):
    v = Vault(tmp_path, audit_log=AuditEventStore(tmp_path), backups=BackupStore(tmp_path))
    v.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    cfg.llm.api_key = "stub"
    save_config(v.root, cfg)
    app = create_app(v, cfg)
    runtime = app.state.web_state.runtime_or_init()
    return TestClient(app), v, runtime


# ------------------------------------------------------------------
# CORE-1 — a UTF-8 BOM before the opening `---` must not demote the
# note to "no frontmatter" (which rewrote title / tags / created_at).
# ------------------------------------------------------------------


def test_bom_prefixed_note_keeps_frontmatter_and_is_not_rewritten(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    nid = new_id()
    p = v.notes_dir / f"{nid}.md"
    raw = (
        f"{_BOM}---\nschema_version: 2\nid: {nid}\ntitle: Real Title\ntags: [physics]\n"
        "created_at: '2020-01-01T00:00:00Z'\nupdated_at: '2020-01-02T00:00:00Z'\n---\nbody\n"
    )
    p.write_text(raw, encoding="utf-8")

    note = v.read_note(p)

    assert note.frontmatter_status == "valid"
    assert note.title == "Real Title"
    assert note.tags == ["physics"]
    assert note.created_at == "2020-01-01T00:00:00Z"
    assert note.body == "body\n"
    assert p.read_text(encoding="utf-8") == raw, "read_note rewrote a complete BOM note"


def test_bom_prefixed_note_without_id_keeps_metadata_and_drops_bom(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    p = v.notes_dir / "from-windows.md"
    p.write_text(f"{_BOM}---\ntitle: Windows Note\ntags: [x]\n---\nhello\n", encoding="utf-8")

    note = v.read_note(p)

    assert note.title == "Windows Note"
    assert note.tags == ["x"]
    on_disk = p.read_bytes()
    assert not on_disk.startswith(b"\xef\xbb\xbf"), "write re-added the BOM"
    assert on_disk.count(b"---\n") == 2, "old frontmatter block was pushed into the body"
    assert Note.from_file(p).id == note.id

    # An edit keeps the file BOM-free and single-frontmatter too.
    note.body = "edited"
    v.write_note(note)
    assert not p.read_bytes().startswith(b"\xef\xbb\xbf")
    assert Note.from_file(p).title == "Windows Note"


# ------------------------------------------------------------------
# CORE-4 — non-string YAML keys must not break saves; `source` must
# come back as str | None.
# ------------------------------------------------------------------


_ODD_KEYS = "2024-05-01: hiking\n1: first\nyes: affirmative\non: switch\n"


def test_note_with_non_string_keys_can_be_edited_and_round_trips(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    nid = new_id()
    p = v.notes_dir / f"{nid}.md"
    p.write_text(f"---\nschema_version: 2\nid: {nid}\ntitle: t\n{_ODD_KEYS}---\nbody\n", "utf-8")

    note = v.read_note(p)
    note.body = "edited"
    v.write_note(note)  # raised TypeError: keywords must be strings

    again = Note.from_file(p)
    assert again.body.strip() == "edited"
    assert again.extra_meta == {
        "2024-05-01": "hiking",
        "1": "first",
        "yes": "affirmative",
        "on": "switch",
    }


def test_note_with_non_string_keys_survives_trash_and_restore(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    nid = new_id()
    p = v.notes_dir / f"{nid}.md"
    p.write_text(f"---\nschema_version: 2\nid: {nid}\ntitle: t\n{_ODD_KEYS}---\nbody\n", "utf-8")

    trashed = v.trash_note(p)
    restored = v.restore_note(trashed)

    assert Note.from_file(restored).extra_meta["2024-05-01"] == "hiking"


def test_note_without_id_and_non_string_keys_gets_an_id(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    p = v.notes_dir / "obsidian.md"
    p.write_text(f"---\ntitle: trip log\n{_ODD_KEYS}---\nbody\n", "utf-8")

    note = v.read_note(p)  # raised TypeError

    assert Note.from_file(p).id == note.id
    assert note.title == "trip log"


def test_unquoted_wikilink_source_is_a_string(tmp_path: Path) -> None:
    client, v, runtime = _app(tmp_path)
    nid = new_id()
    p = v.notes_dir / f"{nid}.md"
    p.write_text(
        f"---\nschema_version: 2\nid: {nid}\ntitle: t\nsource: [[Some Paper]]\n---\nbody\n",
        "utf-8",
    )
    note = v.read_note(p)
    assert note.source == "[[Some Paper]]"
    runtime.index.upsert_note(note, chunk_size=400, chunk_overlap=40)

    r = client.get(f"/api/notes/{nid}")

    assert r.status_code == 200, r.text
    assert r.json()["source"] == "[[Some Paper]]"


# ------------------------------------------------------------------
# WEB-2 — a note with `id` but no `updated_at` must report a stable
# updated_at so the editor's conflict check doesn't 409 every save.
# ------------------------------------------------------------------


def test_note_without_updated_at_reports_file_mtime(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    nid = new_id()
    p = v.notes_dir / f"{nid}.md"
    p.write_text(f"---\nid: {nid}\ntitle: t\n---\nbody\n", "utf-8")
    os.utime(p, (1_600_000_000, 1_600_000_000))

    assert v.read_note(p).updated_at == "2020-09-13T12:26:40Z"
    assert Note.from_file(p).updated_at == "2020-09-13T12:26:40Z"


def test_editor_can_save_note_without_updated_at(tmp_path: Path) -> None:
    client, v, runtime = _app(tmp_path)
    nid = new_id()
    p = v.notes_dir / f"{nid}.md"
    p.write_text(f"---\nid: {nid}\ntitle: Imported\n---\nbody\n", "utf-8")
    runtime.index.upsert_note(v.read_note(p), chunk_size=400, chunk_overlap=40)

    loaded = client.get(f"/api/notes/{nid}").json()
    time.sleep(1.1)  # now_iso() has second resolution
    r = client.put(
        f"/api/notes/{nid}",
        json={
            "title": loaded["title"],
            "tags": [],
            "body": "typed",
            "base_updated_at": loaded["updated_at"],
        },
    )

    assert r.status_code == 200, r.text
    assert Note.from_file(p).body.strip() == "typed"


# ------------------------------------------------------------------
# CORE-6 — a corrupted note with a non-ULID filename must keep one id
# across reads (it used to mint a fresh ULID each time).
# ------------------------------------------------------------------


def test_corrupted_note_with_plain_filename_has_stable_id(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    (v.notes_dir / "inbox").mkdir()
    p = v.notes_dir / "inbox" / "meeting notes.md"
    p.write_text("---\ntitle: broken\nno closing marker\n", "utf-8")

    first = v.read_note(p)
    second = v.read_note(p)

    assert first.frontmatter_status == "corrupted"
    assert first.id == second.id == Note.from_file(p).id
    assert is_safe_note_id(first.id)
    # The file is left untouched (no auto-repair of corrupted notes).
    assert p.read_text("utf-8") == "---\ntitle: broken\nno closing marker\n"


def test_corrupted_notes_with_same_name_in_different_folders_get_distinct_ids(
    tmp_path: Path,
) -> None:
    v = _mk_vault(tmp_path)
    for folder in ("a", "b"):
        (v.notes_dir / folder).mkdir()
        (v.notes_dir / folder / "todo.md").write_text("---\ntitle: x\n", "utf-8")

    ids = {Note.from_file(v.notes_dir / f / "todo.md").id for f in ("a", "b")}

    assert len(ids) == 2
