"""2026-12 audit — Drive sync core regression tests.

Each test locks the fix for one finding of the 2026-12 sync audit:

- SYNC-9: restore-vault must reject a Drive note name that escapes the
  restore folder.
- SYNC-8: a Drive delete answering 404/410 is done, not retried forever.
- SYNC-4: a save landing between the drainer's note lookup and the
  upload must not be marked synced.
- SYNC-2 / SYNC-3: non-note vault files and attachments settle a
  local/remote divergence (adopt identical copies, last writer wins
  with the losing copy backed up) instead of retrying forever or
  forking into duplicate Drive files.
- SYNC-1: preflight never materializes a Drive copy over an entity
  that is already tracked.
- SYNC-6: the realtime cursor persisted after preflight is the one
  captured before the scan.
- SYNC-10: every credentials lookup honors ``sync.token_path``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from knowlet.core.backups import BackupStore
from knowlet.core.sync.files import DriveFile, DriveFileBrief, RemoteVersionMismatchError
from knowlet.core.sync.push import drive_appdata_name
from knowlet.core.sync.restore import restore_vault_from_drive
from knowlet.core.sync.state import FileState, SyncStateStore
from knowlet.core.vault import Vault
from knowlet.core.vault_identity import write_vault_id


def _vault(tmp_path: Path, name: str = "v") -> Vault:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    v = Vault(root, backups=BackupStore(root))
    v.init_layout()
    return v


# ------------------------------------------------------------------
# SYNC-9 — restore-vault path traversal through the Drive note name
# ------------------------------------------------------------------


def test_restore_vault_rejects_note_id_escaping_the_vault(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vault = _vault(tmp_path, "Restored")
    write_vault_id(vault.root, "01REMOTEVAULTID000000000000")
    evil_name = drive_appdata_name("note", "../../../escaped.md", vault_root=vault.root)
    drive_files = {"DRIVE-EVIL": DriveFileBrief(name=evil_name, head_revision_id="rev-1")}
    monkeypatch.setattr(
        "knowlet.core.sync.restore.list_appdata_revisions", lambda _service: drive_files
    )
    monkeypatch.setattr(
        "knowlet.core.sync.restore.download_file",
        lambda _service, _fid: b"---\ntitle: evil\n---\npwned\n",
    )

    report = restore_vault_from_drive(object(), vault_root=vault.root)

    assert report.materialized_count == 0
    assert report.skipped_count == 1
    escaped = [p for p in tmp_path.rglob("escaped.md")]
    assert escaped == [], f"restore wrote outside the vault: {escaped}"
