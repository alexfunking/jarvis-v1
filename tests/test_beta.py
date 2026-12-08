"""The beta: a test copy of Jarvis (scripts/beta.ps1) that reaches nobody, and the /beta chat command."""

from __future__ import annotations

from pathlib import Path

import pytest

from jarvis.brain import workspace
from jarvis.brain.config import ConfigError, Settings

TOKEN = "t" * 32


def env(**extra: str) -> dict[str, str]:
    return {"JARVIS_TOKEN": TOKEN, "JARVIS_TELEGRAM_TOKEN": "bot:1", "TELEGRAM_BOT_TOKEN": "bot:2",
            "BRIEF_EMAIL_ACCOUNT": "me@example.com", "BRIEF_CALENDAR_URLS": "https://cal.example/x.ics",
            "JARVIS_SYNC_HOST": "100.1.2.3", "JARVIS_PEER_URL": "http://100.1.2.4:8710",
            "JARVIS_SYNC_TOKEN": "s" * 32, "JARVIS_EXTRA_HOSTS": "100.1.2.3", **extra}


def test_a_beta_brain_reaches_nobody(tmp_path: Path) -> None:
    settings = Settings.load(tmp_path / ".env", env(JARVIS_BETA="1", JARVIS_PORT="8701"))
    assert settings.beta and settings.port == 8701
    assert not (settings.sync or settings.autoupdate or settings.ears or settings.browser)
    assert settings.jarvis_telegram_token == settings.telegram_token == settings.brief_email_account == ""
    assert settings.brief_calendar_urls == () and settings.extra_hosts == ()


def test_the_real_brain_is_unchanged(tmp_path: Path) -> None:
    settings = Settings.load(tmp_path / ".env", env())
    assert not settings.beta and settings.sync and settings.jarvis_telegram_token == "bot:1"


def test_a_beta_needs_its_own_port_and_never_runs_as_the_backup(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        Settings.load(tmp_path / ".env", env(JARVIS_BETA="1"))
    with pytest.raises(ConfigError):
        Settings.load(tmp_path / ".env", env(JARVIS_BETA="1", JARVIS_PORT="8701", JARVIS_ROLE="backup",
                                             JARVIS_PRIMARY_URL="http://100.1.2.4:8700"))


def test_beta_command_gives_the_chat_the_trusted_beta_copy(tmp_path: Path) -> None:
    spaces = workspace.Workspaces(tmp_path / "w.json", beta_dir=tmp_path / "jarvis-beta")
    assert workspace.is_command("/beta")
    reply = spaces.command("c1", "/beta")
    assert reply is not None and "8701" in reply
    found = spaces.get("c1")
    assert found is not None and found.beta and found.trusted and found.folder == (tmp_path / "jarvis-beta").resolve()
    # It is kept across a restart, and /beta off ends it.
    assert workspace.Workspaces(tmp_path / "w.json").get("c1") == found
    spaces.command("c1", "/beta off")
    assert spaces.get("c1") is None


def test_only_a_beta_chat_runs_the_beta_script_without_asking() -> None:
    rule = f"Bash({workspace.beta_command()}:*)"
    assert rule in workspace.bash_rules(beta=True)
    assert rule not in workspace.bash_rules()
    assert "beta.ps1" in workspace.beta_command()
    beta = workspace.Workspace(Path("x"), trusted=True, beta=True)
    assert "BETA" in workspace.instructions(beta, changes=True)
    assert "only read" in workspace.instructions(beta, changes=False)


def test_the_beta_itself_has_no_beta(tmp_path: Path) -> None:
    reply = workspace.Workspaces(tmp_path / "w.json").command("c1", "/beta")
    assert reply is not None and "no beta here" in reply
