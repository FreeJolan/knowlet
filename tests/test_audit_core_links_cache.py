"""Regression tests for CORE-7 (2026-12 audit): backlinks re-read and
YAML-parsed every note in the vault on every note open (2-3.5 s at 5k
notes). Link scans now reuse what they parsed until a file changes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import knowlet.core.note as note_mod
from knowlet.core.backlinks import find_backlinks
from knowlet.core.graph import build_graph
from knowlet.core.note import Note, new_id
from knowlet.core.vault import Vault


def _count_parses(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    real = note_mod._classify_frontmatter

    def counting(raw_text: str) -> Any:
        calls.append(1)
        return real(raw_text)

    monkeypatch.setattr(note_mod, "_classify_frontmatter", counting)
    return calls


def _vault_with_links(tmp_path: Path) -> tuple[Vault, Note, Note, Note]:
    v = Vault(tmp_path)
    v.init_layout()
    target = Note(id=new_id(), title="Target", body="the target")
    linker = Note(id=new_id(), title="Linker", body="see [[Target]] here")
    other = Note(id=new_id(), title="Other", body="no links yet")
    for n in (target, linker, other):
        v.write_note(n)
    return v, target, linker, other


def test_backlinks_reparse_only_files_that_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    v, target, linker, other = _vault_with_links(tmp_path)
    calls = _count_parses(monkeypatch)

    first = find_backlinks("Target", v.iter_note_paths(), exclude_id=target.id)
    assert [b.source_id for b in first] == [linker.id]
    calls.clear()

    second = find_backlinks("Target", v.iter_note_paths(), exclude_id=target.id)

    assert second == first
    assert calls == [], "unchanged notes were parsed again"

    other.body = "now links [[Target]] too"
    v.write_note(other)
    calls.clear()

    third = find_backlinks("Target", v.iter_note_paths(), exclude_id=target.id)

    assert len(calls) == 1, "only the edited note should be re-parsed"
    assert {b.source_id for b in third} == {linker.id, other.id}


def test_graph_with_cached_links_matches_body_reader(tmp_path: Path) -> None:
    from knowlet.core.backlinks import note_links

    v, target, linker, _other = _vault_with_links(tmp_path)
    metas = [
        {"id": n.id, "title": n.title, "path": str(p)}
        for p in v.iter_note_paths()
        for n in [Note.from_file(p)]
    ]

    graph = build_graph(
        metas,
        folder_for=v.folder_of,
        read_links=lambda p: note_links(Path(p)).links,
    )

    assert [(e.source, e.target) for e in graph.edges] == [(linker.id, target.id)]
