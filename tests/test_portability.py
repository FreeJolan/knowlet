"""Phase 2 E — vault export / import round-trip + merge import tests.

Pytest layout follows the same patterns as test_favorites.py: hot
fixtures via knowlet.core.vault.Vault into a tmp_path, then exercise
the portability module directly. Web-layer endpoint tests live in
test_web_portability.py.
"""

from __future__ import annotations

import json
import tomllib
import zipfile
from pathlib import Path

import pytest

from knowlet.config import KnowletConfig, save_config
from knowlet.core.note import Note, new_id
from knowlet.core.portability import (
    MANIFEST_FILENAME,
    ExportManifest,
    build_export_archive,
    detect_archive_mode,
    merge_directory,
    restore_archive,
)
from knowlet.core.vault import Vault

# ----------------------------------------------------- helpers


def _seeded_vault(tmp_path: Path) -> Vault:
    v = Vault(tmp_path / "v")
    v.init_layout()
    n1 = Note(id=new_id(), title="alpha", body="# alpha\n\nbody one")
    n2 = Note(id=new_id(), title="beta", body="# beta\n\nbody two")
    v.write_note(n1)
    v.write_note(n2)
    # An attachment.
    att_dir = v.notes_dir / "_attachments"
    att_dir.mkdir(parents=True, exist_ok=True)
    (att_dir / "fake.png").write_bytes(b"PNGBYTES")
    # A .knowlet file we expect to round-trip.
    (v.state_dir / "favorites.json").write_text('{"ids": ["FAKE"]}', encoding="utf-8")
    # And a sensitive file we expect to be EXCLUDED.
    (v.state_dir / "sync_credentials.json").write_text(
        '{"token": "should-not-be-in-archive"}', encoding="utf-8"
    )
    # An excluded subdir.
    snap_dir = v.state_dir / "snapshots" / "2026-05-12T00-00-00Z"
    snap_dir.mkdir(parents=True, exist_ok=True)
    (snap_dir / "marker.txt").write_text("should-not-export", encoding="utf-8")
    return v


# ----------------------------------------------------- export


def test_export_writes_archive_with_manifest(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    out = tmp_path / "vault.zip"
    result = build_export_archive(vault_root=v.root, output_path=out)
    assert out.exists()
    assert result.manifest.note_count == 2
    assert result.manifest.attachment_count == 1
    with zipfile.ZipFile(out, "r") as zf:
        names = set(zf.namelist())
        # Manifest at root.
        assert MANIFEST_FILENAME in names
        manifest = ExportManifest.from_json(zf.read(MANIFEST_FILENAME).decode("utf-8"))
        assert manifest.note_count == 2
        assert manifest.attachment_count == 1
        # Notes + attachment round-trip.
        note_md = [n for n in names if n.startswith("notes/") and n.endswith(".md")]
        assert len(note_md) == 2
        assert "notes/_attachments/fake.png" in names
        # Kept .knowlet entries.
        assert ".knowlet/favorites.json" in names
        # Excluded entries.
        assert all("sync_credentials.json" not in n for n in names), (
            f"credentials leaked into archive: {names}"
        )
        assert all("snapshots/" not in n for n in names), f"snapshots leaked into archive: {names}"
        assert all("index.sqlite" not in n for n in names), f"index leaked: {names}"


def test_export_omits_excluded_paths_even_when_present(
    tmp_path: Path,
) -> None:
    v = _seeded_vault(tmp_path)
    # Drop a fake index so we verify exclusion robustly.
    (v.state_dir / "index.sqlite").write_text("FAKE", encoding="utf-8")
    out = tmp_path / "vault.zip"
    build_export_archive(vault_root=v.root, output_path=out)
    with zipfile.ZipFile(out, "r") as zf:
        names = set(zf.namelist())
    assert all("index.sqlite" not in n for n in names)


# ----------------------------------------------------- detect_archive_mode


def test_detect_mode_restore_for_knowlet_export(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    out = tmp_path / "vault.zip"
    build_export_archive(vault_root=v.root, output_path=out)
    assert detect_archive_mode(out) == "restore"


def test_detect_mode_merge_for_plain_markdown_zip(tmp_path: Path) -> None:
    plain = tmp_path / "plain.zip"
    with zipfile.ZipFile(plain, "w") as zf:
        zf.writestr("foo.md", "# foo\n")
        zf.writestr("bar.md", "# bar\n")
    assert detect_archive_mode(plain) == "merge"


def test_detect_mode_merge_for_plain_directory(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "foo.md").write_text("# foo\n", encoding="utf-8")
    assert detect_archive_mode(src) == "merge"


# ----------------------------------------------------- restore


def test_restore_unpacks_to_target(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    archive = tmp_path / "vault.zip"
    build_export_archive(vault_root=v.root, output_path=archive)
    target = tmp_path / "restored"
    report = restore_archive(archive_path=archive, target_dir=target, dry_run=False)
    assert report.mode == "restore"
    assert report.notes_created == 2
    assert (target / MANIFEST_FILENAME).exists()
    # Notes survived.
    restored_md = list((target / "notes").rglob("*.md"))
    assert len(restored_md) == 2


def test_restore_refuses_non_empty_target(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    archive = tmp_path / "vault.zip"
    build_export_archive(vault_root=v.root, output_path=archive)
    target = tmp_path / "occupied"
    target.mkdir()
    (target / "unrelated.txt").write_text("hi", encoding="utf-8")
    with pytest.raises(FileExistsError):
        restore_archive(archive_path=archive, target_dir=target, dry_run=False)


def test_restore_dry_run_reports_without_writing(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    archive = tmp_path / "vault.zip"
    build_export_archive(vault_root=v.root, output_path=archive)
    target = tmp_path / "preview"
    report = restore_archive(archive_path=archive, target_dir=target, dry_run=True)
    assert report.dry_run is True
    assert not target.exists()  # nothing written
    assert report.notes_created == 2


def test_restore_rejects_non_knowlet_zip(tmp_path: Path) -> None:
    plain = tmp_path / "plain.zip"
    with zipfile.ZipFile(plain, "w") as zf:
        zf.writestr("foo.md", "# foo\n")
    with pytest.raises(ValueError, match=r"MANIFEST\.json"):
        restore_archive(
            archive_path=plain,
            target_dir=tmp_path / "out",
            dry_run=False,
        )


# ----------------------------------------------------- secrets


def _vault_with_secret_config(tmp_path: Path) -> Vault:
    v = _seeded_vault(tmp_path)
    cfg = KnowletConfig()
    cfg.llm.api_key = "sk-llm-secret"
    cfg.llm.model = "keep-this-model"
    cfg.web_search.brave_api_key = "brave-secret"
    cfg.web_search.tavily_api_key = "tavily-secret"
    # No sync snapshot: the seeded fake sync_credentials.json isn't loadable.
    save_config(v.root, cfg, sync_snapshot=False)
    return v


def test_export_keeps_api_keys_out_of_the_archive(tmp_path: Path) -> None:
    # The archive is a plain 0644 file users share as a backup; the
    # plaintext keys in config.toml must not ride along.
    v = _vault_with_secret_config(tmp_path)
    archive = tmp_path / "vault.zip"
    build_export_archive(vault_root=v.root, output_path=archive)
    with zipfile.ZipFile(archive, "r") as zf:
        blobs = {n: zf.read(n) for n in zf.namelist()}
    for name, data in blobs.items():
        for secret in (b"sk-llm-secret", b"brave-secret", b"tavily-secret"):
            assert secret not in data, f"{secret!r} leaked via {name}"
    # The non-secret settings still travel so a restore keeps them.
    restored = tomllib.loads(blobs[".knowlet/config.toml"].decode("utf-8"))
    assert restored["llm"]["model"] == "keep-this-model"
    assert "api_key" not in restored["llm"]


def test_restore_makes_config_owner_only(tmp_path: Path) -> None:
    # Archives made before the scrub still carry keys: whatever lands
    # in the restored config.toml must not be world-readable.
    archive = tmp_path / "old-export.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(MANIFEST_FILENAME, '{"schema_version": 1}')
        zf.writestr(".knowlet/config.toml", '[llm]\napi_key = "sk-old"\n')
        zf.writestr("notes/a.md", "# a\n")
    target = tmp_path / "restored"
    restore_archive(archive_path=archive, target_dir=target, dry_run=False)
    mode = (target / ".knowlet" / "config.toml").stat().st_mode & 0o777
    assert mode == 0o600, oct(mode)


# ----------------------------------------------------- merge


def test_merge_synthesizes_frontmatter_for_plain_md(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    src = tmp_path / "import-src"
    src.mkdir()
    (src / "external.md").write_text("# External\n\nfrom another tool", encoding="utf-8")
    report = merge_directory(
        source_dir=src,
        vault_root=v.root,
        existing_titles=["alpha", "beta"],
        dry_run=False,
    )
    assert report.mode == "merge"
    assert report.notes_created == 1
    assert report.notes_renamed == 0
    # Imported under imported/YYYY-MM-DD/
    imported = list((v.notes_dir / "imported").rglob("*.md"))
    assert len(imported) == 1
    # The imported file has knowlet frontmatter now.
    note = Note.from_file(imported[0])
    assert note.title == "External"
    assert note.frontmatter_status == "valid"


def test_merge_titles_obsidian_notes_from_their_filenames(tmp_path: Path) -> None:
    # Obsidian keeps the title in the filename ([[Quantum entanglement]]
    # links resolve by it). Priority: frontmatter title, first H1, stem.
    v = _seeded_vault(tmp_path)
    src = tmp_path / "obsidian"
    src.mkdir()
    (src / "Quantum entanglement.md").write_text(
        "Spooky action at a distance.\n\n## Bell tests\n", encoding="utf-8"
    )
    (src / "Reading list.md").write_text("---\ntags: [books]\n---\n- Dune\n", encoding="utf-8")
    (src / "Tagged heading.md").write_text(
        "---\ntags: [x]\n---\n# Heading wins\n\nbody\n", encoding="utf-8"
    )
    (src / "Has title.md").write_text(
        "---\ntitle: Frontmatter wins\n---\n# Not this\n", encoding="utf-8"
    )
    (src / "Broken yaml.md").write_text("---\ntitle: [oops\n---\nbody\n", encoding="utf-8")
    report = merge_directory(
        source_dir=src,
        vault_root=v.root,
        existing_titles=["alpha", "beta"],
        dry_run=False,
    )
    assert report.notes_created == 5
    titles = {Note.from_file(p).title for p in (v.notes_dir / "imported").rglob("*.md")}
    assert titles == {
        "Quantum entanglement",
        "Reading list",
        "Heading wins",
        "Frontmatter wins",
        "Broken yaml",
    }


def test_merge_renames_title_collisions(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    src = tmp_path / "import-src"
    src.mkdir()
    (src / "alpha.md").write_text("# alpha\n\nfrom export", encoding="utf-8")
    report = merge_directory(
        source_dir=src,
        vault_root=v.root,
        existing_titles=["alpha", "beta"],
        dry_run=False,
    )
    assert report.notes_renamed == 1
    # Imported note title got (imported) suffix.
    imported = list((v.notes_dir / "imported").rglob("*.md"))
    assert len(imported) == 1
    note = Note.from_file(imported[0])
    assert "imported" in note.title.lower()


def test_merge_skips_empty_files(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    src = tmp_path / "import-src"
    src.mkdir()
    (src / "empty.md").write_text("   \n  \n", encoding="utf-8")
    (src / "real.md").write_text("# real\n", encoding="utf-8")
    report = merge_directory(
        source_dir=src,
        vault_root=v.root,
        existing_titles=[],
        dry_run=False,
    )
    assert report.notes_created == 1
    assert report.notes_skipped == 1


def test_merge_dry_run_writes_nothing(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    src = tmp_path / "import-src"
    src.mkdir()
    (src / "p.md").write_text("# p\n", encoding="utf-8")
    report = merge_directory(
        source_dir=src,
        vault_root=v.root,
        existing_titles=[],
        dry_run=True,
    )
    assert report.dry_run is True
    assert report.notes_created == 1
    assert not (v.notes_dir / "imported").exists()


def test_merge_copies_orphan_attachments(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    src = tmp_path / "import-src"
    src.mkdir()
    (src / "alpha-clone.md").write_text("# alpha-clone\n", encoding="utf-8")
    (src / "_attachments").mkdir()
    (src / "_attachments" / "imported.png").write_bytes(b"NEWPNG")
    merge_directory(
        source_dir=src,
        vault_root=v.root,
        existing_titles=[],
        dry_run=False,
    )
    assert (v.notes_dir / "_attachments" / "imported.png").exists()
    # Original attachment still there.
    assert (v.notes_dir / "_attachments" / "fake.png").exists()


def test_merge_preserves_existing_knowlet_notes(tmp_path: Path) -> None:
    """If a source file already has a valid knowlet frontmatter,
    keep its ULID + metadata rather than re-synthesizing."""
    v = _seeded_vault(tmp_path)
    src = tmp_path / "import-src"
    src.mkdir()
    existing_id = new_id()
    existing_note = Note(id=existing_id, title="preserved", body="kept")
    (src / f"{existing_id}.md").write_text(existing_note.to_markdown(), encoding="utf-8")
    merge_directory(
        source_dir=src,
        vault_root=v.root,
        existing_titles=[],
        existing_ids=[],
        dry_run=False,
    )
    imported = list((v.notes_dir / "imported").rglob("*.md"))
    assert len(imported) == 1
    note = Note.from_file(imported[0])
    assert note.id == existing_id
    assert note.title == "preserved"


def test_merge_skips_id_collisions(tmp_path: Path) -> None:
    """Re-importing one's own export must not create duplicates of
    notes already in the live vault. Same-ID rows are reported as
    skipped, never overwritten."""
    v = _seeded_vault(tmp_path)
    src = tmp_path / "import-src"
    src.mkdir()
    duplicate_id = new_id()
    duplicate = Note(id=duplicate_id, title="dup", body="from-export")
    (src / f"{duplicate_id}.md").write_text(duplicate.to_markdown(), encoding="utf-8")
    (src / "fresh.md").write_text("# fresh\n\nbody", encoding="utf-8")
    report = merge_directory(
        source_dir=src,
        vault_root=v.root,
        existing_titles=[],
        existing_ids=[duplicate_id],  # already in vault
        dry_run=False,
    )
    assert report.notes_created == 1  # only "fresh.md"
    assert report.notes_skipped == 1
    # Verify the imported folder contains exactly one note, and it's
    # the fresh one, not the duplicate.
    imported = list((v.notes_dir / "imported").rglob("*.md"))
    assert len(imported) == 1
    assert duplicate_id not in imported[0].name


def test_cli_merge_of_own_export_adds_no_duplicates_or_templates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `vault export` → `vault import --mode merge` must behave like the
    # web import: same-id notes skip, `notes/_templates/` stays out.
    from typer.testing import CliRunner

    from knowlet.cli.main import app

    v = Vault(tmp_path / "v")
    v.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    save_config(v.root, cfg)
    monkeypatch.setenv("KNOWLET_VAULT", str(v.root))
    for title in ("alpha", "beta"):
        v.write_note(Note(id=new_id(), title=title, body=f"{title} body"))
    tpl_dir = v.notes_dir / "_templates"
    tpl_dir.mkdir()
    tpl = Note(id=new_id(), title="daily", body="# {{date}}\n")
    (tpl_dir / f"{tpl.id}.md").write_text(tpl.to_markdown(), encoding="utf-8")
    archive = tmp_path / "x.zip"

    runner = CliRunner()
    r = runner.invoke(app, ["vault", "export", str(archive)])
    assert r.exit_code == 0, r.output
    r = runner.invoke(app, ["vault", "import", str(archive), "--mode", "merge"])
    assert r.exit_code == 0, r.output

    assert not (v.notes_dir / "imported").exists(), list((v.notes_dir / "imported").rglob("*"))
    ids = [Note.from_file(p).id for p in v.iter_note_paths()]
    assert len(ids) == len(set(ids)) == 3


def test_cli_merge_queues_new_notes_for_drive_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The web import marks merged notes dirty; the CLI merge must leave the
    # same sync trail, or the notes wait for the next web session's sweep.
    from typer.testing import CliRunner

    from knowlet.cli.main import app
    from knowlet.core.sync.state import SyncStateStore
    from tests.test_sync_vault_files import _seed_creds

    v = Vault(tmp_path / "v")
    v.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    save_config(v.root, cfg)
    _seed_creds(v)
    monkeypatch.setenv("KNOWLET_VAULT", str(v.root))
    src = tmp_path / "obsidian"
    src.mkdir()
    (src / "Quantum entanglement.md").write_text("spooky\n", encoding="utf-8")

    r = CliRunner().invoke(app, ["vault", "import", str(src), "--mode", "merge"])
    assert r.exit_code == 0, r.output

    [path] = list(v.iter_note_paths())
    store = SyncStateStore(v.root)
    try:
        row = store.get_file_state("note", Note.from_file(path).id)
    finally:
        store.close()
    assert row is not None and row.dirty


# ----------------------------------------------------- round-trip


def test_export_then_restore_preserves_note_content(tmp_path: Path) -> None:
    v = _seeded_vault(tmp_path)
    archive = tmp_path / "vault.zip"
    build_export_archive(vault_root=v.root, output_path=archive)
    target = tmp_path / "restored"
    restore_archive(archive_path=archive, target_dir=target, dry_run=False)
    src_notes = sorted(Note.from_file(p).title for p in v.notes_dir.glob("*.md"))
    restored_notes = sorted(Note.from_file(p).title for p in (target / "notes").glob("*.md"))
    assert src_notes == restored_notes


def test_export_manifest_records_knowlet_version(tmp_path: Path) -> None:
    from knowlet import __version__

    v = _seeded_vault(tmp_path)
    archive = tmp_path / "vault.zip"
    build_export_archive(vault_root=v.root, output_path=archive)
    with zipfile.ZipFile(archive, "r") as zf:
        manifest_raw = zf.read(MANIFEST_FILENAME).decode("utf-8")
    payload = json.loads(manifest_raw)
    assert payload["knowlet_version"] == __version__
