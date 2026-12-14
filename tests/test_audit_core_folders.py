"""Regression tests for the 2026-12 folder-operation audit findings.

Each test fails against the pre-fix code: renaming a folder only by
case failing with "target exists" on case-insensitive filesystems
(CORE-10) and folder renames / moves into the reserved ``_attachments``
/ ``_templates`` names being accepted, which hid their notes (WEB-4).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from knowlet.config import KnowletConfig, save_config
from knowlet.core.note import Note, new_id
from knowlet.core.vault import Vault
from knowlet.web.server import create_app


def _mk_vault(tmp_path: Path) -> Vault:
    v = Vault(tmp_path)
    v.init_layout()
    return v


def _app(tmp_path: Path):
    v = _mk_vault(tmp_path)
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    cfg.llm.api_key = "stub"
    save_config(v.root, cfg)
    app = create_app(v, cfg)
    runtime = app.state.web_state.runtime_or_init()
    return TestClient(app), v, runtime


def _case_insensitive(directory: Path) -> bool:
    probe = directory / "Case-Probe"
    probe.mkdir()
    try:
        return (directory / "case-probe").exists()
    finally:
        probe.rmdir()


def _folder_names(v: Vault) -> set[str]:
    return {p.name for p in v.notes_dir.iterdir() if p.is_dir() and not p.name.startswith(".")}


# ------------------------------------------------------------------
# CORE-10 — a case-only folder rename must work on macOS.
# ------------------------------------------------------------------


def test_rename_folder_changes_only_the_case(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    note = Note(id=new_id(), title="inside", body="b")
    v.write_note(note, folder="projects")

    new_path = v.rename_folder("projects", "Projects")

    assert new_path.name == "Projects"
    assert "Projects" in _folder_names(v)
    assert "projects" not in _folder_names(v)
    assert (v.notes_dir / "Projects" / note.filename).is_file()


def test_rename_folder_case_only_through_the_api(tmp_path: Path) -> None:
    client, v, runtime = _app(tmp_path)
    note = Note(id=new_id(), title="inside", body="b")
    v.write_note(note, folder="projects")
    runtime.index.upsert_note(note, chunk_size=400, chunk_overlap=40)

    r = client.patch("/api/folders", json={"path": "projects", "new_name": "Projects"})

    assert r.status_code == 200, r.text
    assert r.json()["path"] == "Projects"
    meta = runtime.index.get_note_meta(note.id)
    assert v.folder_of(v.resolve_note_path_from_index(meta["path"])) == "Projects"


def test_moving_into_a_case_variant_of_the_current_folder_is_a_no_op(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    if not _case_insensitive(v.notes_dir):
        pytest.skip("case-sensitive filesystem: the two names are different folders")
    note = Note(id=new_id(), title="inside", body="b")
    note_path = v.write_note(note, folder="Projects")
    v.mkdir_folder("Projects/sub")

    assert v.move_note(note_path, "projects") == note_path
    assert v.move_folder("Projects/sub", "projects") == v.notes_dir / "Projects" / "sub"
    assert note_path.is_file()


# ------------------------------------------------------------------
# WEB-4 — reserved top-level names can't be reached by rename / move.
# ------------------------------------------------------------------


@pytest.mark.parametrize("reserved", ["_attachments", "_templates"])
def test_rename_folder_to_reserved_name_is_rejected(tmp_path: Path, reserved: str) -> None:
    client, v, _runtime = _app(tmp_path)
    v.mkdir_folder("proj")

    r = client.patch("/api/folders", json={"path": "proj", "new_name": reserved})

    assert r.status_code == 400, r.text
    assert (v.notes_dir / "proj").is_dir()
    assert not (v.notes_dir / reserved).exists()


def test_rename_nested_folder_to_reserved_name_is_allowed(tmp_path: Path) -> None:
    v = _mk_vault(tmp_path)
    v.mkdir_folder("proj/assets")

    assert v.rename_folder("proj/assets", "_attachments").is_dir()


def test_move_folder_cannot_create_a_reserved_top_level_folder(tmp_path: Path) -> None:
    client, v, _runtime = _app(tmp_path)
    v.mkdir_folder("proj/_attachments")
    v.mkdir_folder("other")

    r = client.post("/api/folders/move", json={"src": "proj/_attachments", "dst_parent": ""})
    assert r.status_code == 400, r.text
    r = client.post("/api/folders/move", json={"src": "other", "dst_parent": "_templates"})
    assert r.status_code == 400, r.text

    assert not (v.notes_dir / "_attachments").exists()
    assert (v.notes_dir / "other").is_dir()
