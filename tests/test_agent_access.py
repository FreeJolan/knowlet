"""ADR-0030 — installing the knowlet Skill / command for external agents
(P11-P13), the vault change cursor the app polls (P14), and agent
provenance surfacing in the web API (P15)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from knowlet.cli.main import app as cli_app
from knowlet.config import KnowletConfig, save_config
from knowlet.core import agent_access
from knowlet.core.audit_log import AuditEventStore
from knowlet.core.backups import BackupStore
from knowlet.core.vault import Vault
from knowlet.web.server import create_app

runner = CliRunner()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    return h


def _cli_ok(*argv: str) -> Any:
    result = runner.invoke(cli_app, list(argv))
    assert result.exit_code == 0, f"{argv}: {result.stdout}\n{result.stderr}"
    return json.loads(result.stdout)


# ------------------------------------------------------------------ P11 skill


def test_bundled_skill_is_valid_agent_skill() -> None:
    files = agent_access.bundled_skill_files()
    skill = files["SKILL.md"].decode("utf-8")
    assert skill.startswith("---\n")
    head = skill.split("---", 2)[1]
    assert "\nname: knowlet\n" in "\n" + head
    assert "description:" in head
    # Antigravity warns above 24 000 bytes; keep well clear.
    assert len(files["SKILL.md"]) < 16_000


def test_skill_install_status_uninstall(home: Path) -> None:
    status = {t["id"]: t for t in _cli_ok("agent", "status", "--json")["skill_targets"]}
    assert status["claude-code"]["detected"] is True
    assert status["claude-code"]["installed"] is False

    out = _cli_ok("agent", "install", "--target", "claude-code", "--json")
    assert [t["id"] for t in out["installed"]] == ["claude-code"]
    skill_dir = home / ".claude" / "skills" / "knowlet"
    assert (skill_dir / "SKILL.md").is_file()

    status = {t["id"]: t for t in _cli_ok("agent", "status", "--json")["skill_targets"]}
    assert status["claude-code"]["installed"] is True
    assert status["claude-code"]["up_to_date"] is True

    (skill_dir / "SKILL.md").write_text("---\nname: knowlet\n---\nold\n", encoding="utf-8")
    status = {t["id"]: t for t in _cli_ok("agent", "status", "--json")["skill_targets"]}
    assert status["claude-code"]["up_to_date"] is False

    _cli_ok("agent", "uninstall", "--target", "claude-code", "--json")
    assert not skill_dir.exists()


def test_skill_install_default_targets_detected_agents(home: Path) -> None:
    out = _cli_ok("agent", "install", "--json")
    ids = {t["id"] for t in out["installed"]}
    # ~/.claude exists → Claude Code; the shared ~/.agents location is
    # always written; Antigravity is not installed on this fake home.
    assert ids == {"claude-code", "agents"}
    assert (home / ".agents" / "skills" / "knowlet" / "SKILL.md").is_file()


def test_skill_install_refuses_to_overwrite_unmanaged_skill(home: Path) -> None:
    foreign = home / ".claude" / "skills" / "knowlet"
    foreign.mkdir(parents=True)
    (foreign / "SKILL.md").write_text("my own skill", encoding="utf-8")
    result = runner.invoke(cli_app, ["agent", "install", "--target", "claude-code", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stderr)["error"]["code"] == "skill_conflict"
    assert (foreign / "SKILL.md").read_text(encoding="utf-8") == "my own skill"
    # Uninstall must not delete a skill knowlet did not install either.
    result = runner.invoke(cli_app, ["agent", "uninstall", "--target", "claude-code", "--json"])
    assert result.exit_code == 1
    assert (foreign / "SKILL.md").exists()


# ------------------------------------------------------------------ P12 command shim


def _fake_cli(tmp_path: Path) -> Path:
    exe = tmp_path / "fake-knowlet-backend"
    exe.write_text(
        '#!/bin/sh\nprintf "%s|%s" "$KNOWLET_DESKTOP_RECENT_VAULTS" "$*"\n', encoding="utf-8"
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


def test_cli_shim_install_runs_bundled_cli(tmp_path: Path, home: Path) -> None:
    exe = _fake_cli(tmp_path)
    bin_dir = home / ".local" / "bin"
    recent = tmp_path / "recent vaults.json"
    out = _cli_ok(
        "agent",
        "install-cli",
        "--bin-dir",
        str(bin_dir),
        "--executable",
        str(exe),
        "--recent-vaults",
        str(recent),
        "--json",
    )
    shim = bin_dir / "knowlet"
    assert out["path"] == str(shim)
    assert os.access(shim, os.X_OK)
    env = {k: v for k, v in os.environ.items() if k != "KNOWLET_DESKTOP_RECENT_VAULTS"}
    ran = subprocess.run(
        [str(shim), "notes", "show", "a b"], capture_output=True, text=True, env=env, check=True
    )
    assert ran.stdout == f"{recent}|notes show a b"

    status = agent_access.cli_shim_status(bin_dir, executable=exe)
    assert status.installed and status.managed and status.points_to_current


def test_cli_shim_does_not_replace_foreign_command(tmp_path: Path, home: Path) -> None:
    bin_dir = home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "knowlet").write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
    with pytest.raises(agent_access.AgentAccessError):
        agent_access.install_cli_shim(bin_dir, executable=_fake_cli(tmp_path))
    assert "mine" in (bin_dir / "knowlet").read_text(encoding="utf-8")


def test_cli_shim_uninstall_only_removes_managed(tmp_path: Path, home: Path) -> None:
    bin_dir = home / ".local" / "bin"
    agent_access.install_cli_shim(bin_dir, executable=_fake_cli(tmp_path))
    agent_access.uninstall_cli_shim(bin_dir)
    assert not (bin_dir / "knowlet").exists()


# ------------------------------------------------------------------ web


def _web(tmp_path: Path) -> tuple[TestClient, Vault, KnowletConfig]:
    root = tmp_path / "vault"
    v = Vault(root, audit_log=AuditEventStore(root), backups=BackupStore(root))
    v.init_layout()
    cfg = KnowletConfig()
    cfg.embedding.backend = "dummy"
    cfg.embedding.dim = 32
    save_config(v.root, cfg, sync_snapshot=False)
    application = create_app(v, cfg)
    application.state.web_state.runtime_or_init()
    return TestClient(application), v, cfg


def _cli(v: Vault, *argv: str) -> Any:
    """Run the CLI in its own process, the way an agent does."""
    env = {**os.environ, "KNOWLET_VAULT": str(v.root)}
    env.pop("CLAUDECODE", None)
    done = subprocess.run(
        [sys.executable, "-m", "knowlet", *argv, "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _external_create(v: Vault, title: str, *, agent: str) -> str:
    note = _cli(
        v, "notes", "new", "--title", title, "--body", "written elsewhere", "--agent", agent
    )
    return str(note["id"])


def _revision(client: TestClient) -> str:
    return str(client.get("/api/vault/revision").json()["revision"])


def test_p14_revision_moves_when_another_process_writes(tmp_path: Path) -> None:
    client, v, _cfg = _web(tmp_path)
    before = _revision(client)
    assert _revision(client) == before
    _external_create(v, "from the CLI", agent="claude-code")
    after = _revision(client)
    assert after != before
    titles = {n["title"] for n in client.get("/api/notes").json()}
    assert "from the CLI" in titles
    _cli(v, "notes", "mkdir", "made-by-cli")
    assert _revision(client) != after


def test_p14_the_apps_own_writes_do_not_move_the_revision(tmp_path: Path) -> None:
    """Otherwise every autosave would refetch the whole UI a few seconds
    later while the user types."""
    client, _v, _cfg = _web(tmp_path)
    created = client.post("/api/notes/new", json={"title": "typed in the app"}).json()
    before = _revision(client)
    for i in range(3):
        r = client.put(
            f"/api/notes/{created['id']}",
            json={"title": "typed in the app", "body": f"draft {i}", "tags": []},
        )
        assert r.status_code == 200
    client.post("/api/folders", json={"path": "app-folder"})
    assert _revision(client) == before


def test_p14_revision_moves_when_drafts_change(tmp_path: Path) -> None:
    client, v, _cfg = _web(tmp_path)
    before = _revision(client)
    from knowlet.core.drafts import Draft, DraftStore

    DraftStore(v.drafts_dir).save(Draft(title="t", body="b"))
    assert _revision(client) != before


def test_p15_origin_in_api_and_cleared_by_user_edit(tmp_path: Path) -> None:
    client, v, _cfg = _web(tmp_path)
    note_id = _external_create(v, "agent wrote this", agent="claude-code")
    got = client.get(f"/api/notes/{note_id}").json()
    assert got["origin"] == {"kind": "ai-drafted", "agent": "claude-code"}

    # A save that changes nothing (editor autosave echo) keeps the mark.
    same = client.put(
        f"/api/notes/{note_id}",
        json={"title": got["title"], "body": got["body"], "tags": got["tags"]},
    ).json()
    assert same["origin"] == {"kind": "ai-drafted", "agent": "claude-code"}

    edited = client.put(
        f"/api/notes/{note_id}",
        json={"title": got["title"], "body": got["body"] + "\nmy own words", "tags": []},
    ).json()
    assert edited["origin"] is None
    raw = Path(edited["path"]).read_text(encoding="utf-8")
    assert "_origin" not in raw


def test_web_agent_access_status_and_skill_install(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    exe = _fake_cli(tmp_path)
    monkeypatch.setenv("KNOWLET_DESKTOP_CLI_PATH", str(exe))
    client, _v, _cfg = _web(tmp_path)
    status = client.get("/api/agent-access").json()
    assert status["cli"]["available"] is True
    assert status["cli"]["installed"] is False
    assert {t["id"] for t in status["skill_targets"]} == {"claude-code", "agents", "antigravity"}

    after = client.post("/api/agent-access/cli/install").json()
    assert after["cli"]["installed"] is True
    assert (home / ".local" / "bin" / "knowlet").exists()

    after = client.post("/api/agent-access/skills/claude-code/install").json()
    target = {t["id"]: t for t in after["skill_targets"]}["claude-code"]
    assert target["installed"] is True

    after = client.post("/api/agent-access/skills/claude-code/uninstall").json()
    assert {t["id"]: t for t in after["skill_targets"]}["claude-code"]["installed"] is False

    assert client.post("/api/agent-access/skills/nope/install").status_code == 404


def test_web_agent_access_answers_without_waiting_for_the_login_shell(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asking the user's login shell for its PATH takes seconds with heavy rc
    files (7 s measured on a real machine). The panel's status and the
    install buttons must not wait for it; the PATH hint has its own call."""
    exe = _fake_cli(tmp_path)
    monkeypatch.setenv("KNOWLET_DESKTOP_CLI_PATH", str(exe))
    probes: list[int] = []

    def slow_shell_path() -> list[str]:
        probes.append(1)
        return ["/usr/bin", "/bin"]

    monkeypatch.setattr(agent_access, "login_shell_path", slow_shell_path)
    client, _v, _cfg = _web(tmp_path)

    assert client.get("/api/agent-access").json()["cli"]["installed"] is False
    assert client.post("/api/agent-access/cli/install").json()["cli"]["installed"] is True
    assert client.post("/api/agent-access/skills/claude-code/install").status_code == 200
    assert probes == []

    path = client.get("/api/agent-access/cli/path").json()
    assert path == {"on_path": False, "shadowed_by": None}
    assert probes == [1]

    bin_dir = home / ".local" / "bin"
    monkeypatch.setattr(agent_access, "login_shell_path", lambda: [str(bin_dir), "/bin"])
    assert client.get("/api/agent-access/cli/path").json() == {
        "on_path": True,
        "shadowed_by": None,
    }


def test_web_cli_install_unavailable_outside_desktop(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KNOWLET_DESKTOP_CLI_PATH", raising=False)
    client, _v, _cfg = _web(tmp_path)
    assert client.get("/api/agent-access").json()["cli"]["available"] is False
    assert client.post("/api/agent-access/cli/install").status_code == 409


def test_uninstall_without_targets_leaves_foreign_skills_alone(home: Path) -> None:
    foreign = home / ".claude" / "skills" / "knowlet"
    foreign.mkdir(parents=True)
    (foreign / "SKILL.md").write_text("mine", encoding="utf-8")
    out = _cli_ok("agent", "uninstall", "--json")
    assert out == {"uninstalled": []}
    assert (foreign / "SKILL.md").exists()
