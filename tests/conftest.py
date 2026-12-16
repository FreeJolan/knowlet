"""Suite-wide isolation.

The CLI falls back to the desktop app's most recently opened vault
(ADR-0030 §5). Without this fixture, a test that runs a command outside
any vault would resolve to the developer's real knowledge base and
could write to it. Agent auto-detection reads ``CLAUDECODE``, which is
set whenever the suite itself runs under Claude Code; clearing it keeps
every test an ordinary user action unless the test opts in.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolate_from_real_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    missing = Path(tmp_path_factory.getbasetemp()) / "no-desktop-recent-vaults.json"
    monkeypatch.setenv("KNOWLET_DESKTOP_RECENT_VAULTS", str(missing))
    for var in ("KNOWLET_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)
