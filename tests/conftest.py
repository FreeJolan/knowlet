"""Suite-wide isolation.

The `knowlet` command the desktop app installs falls back to the app's
most recently opened vault (ADR-0030 §5); a test must never inherit that
from the developer's shell, or a command run outside any vault would
resolve to their real knowledge base and could write to it. Agent
auto-detection reads ``CLAUDECODE``, which is set whenever the suite itself runs under Claude Code; clearing it keeps
every test an ordinary user action unless the test opts in.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_from_real_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("KNOWLET_DESKTOP_RECENT_VAULTS", "KNOWLET_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)
