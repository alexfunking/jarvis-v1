"""Secret intake (secret_intake.py): a pasted token is cut out of the request and filed by place_secret."""

from __future__ import annotations

from pathlib import Path

from jarvis.brain.secret_intake import SecretInbox, scrub_text

TELEGRAM = "123456789:AAFabcdefghijklmnopqrstuvwxyz12345"


def test_a_telegram_token_is_cut_out_and_a_key_line_too(tmp_path: Path) -> None:
    box = SecretInbox(tmp_path, {"jarvis-env": tmp_path / ".env"})
    text = box.scrub(f"here is my bot {TELEGRAM} please file it")
    assert TELEGRAM not in text and "[secret 1: Telegram bot token]" in text and "place_secret" in text
    text = box.scrub("JARVIS_TOKEN=abcdefghijklmnop12345")
    assert "abcdefghijklmnop12345" not in text and "[secret 2: secret value]" in text


def test_plain_requests_pass_through_untouched(tmp_path: Path) -> None:
    box = SecretInbox(tmp_path, {})
    assert box.scrub("what is due this week?") == "what is due this week?"
    assert not (tmp_path / "secret-inbox.json").exists()


def test_place_writes_the_env_file_and_drops_the_slot(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("JARVIS_PORT=8700\nJARVIS_TELEGRAM_TOKEN=old\n", encoding="utf-8")
    box = SecretInbox(tmp_path, {"jarvis-env": env})
    box.scrub(f"token {TELEGRAM}")
    reply = box.place(1, "jarvis-env", "JARVIS_TELEGRAM_TOKEN")
    assert TELEGRAM not in reply and "replaced in" in reply
    assert f"JARVIS_TELEGRAM_TOKEN={TELEGRAM}" in env.read_text(encoding="utf-8")
    assert "JARVIS_TELEGRAM_TOKEN=old" not in env.read_text(encoding="utf-8")
    assert "No secret in slot 1" in box.place(1, "jarvis-env", "JARVIS_TELEGRAM_TOKEN")


def test_unknown_targets_and_bad_keys_write_nothing(tmp_path: Path) -> None:
    box = SecretInbox(tmp_path, {"jarvis-env": tmp_path / ".env"})
    box.scrub(f"token {TELEGRAM}")
    assert "Unknown target" in box.place(1, "../../evil", "X_TOKEN")
    assert "UPPER_SNAKE_CASE" in box.place(1, "jarvis-env", "lower")
    assert not (tmp_path / ".env").exists()
    assert "mcp:<server name>" in box.target_names() or box.target_names() == ["jarvis-env"]


def test_an_mcp_secret_goes_to_its_own_file(tmp_path: Path) -> None:
    box = SecretInbox(tmp_path, {})
    box.scrub(f"token {TELEGRAM}")
    assert "added to mcp:lemida" in box.place(1, "mcp:lemida", "LEMIDA_TOKEN")
    assert f"LEMIDA_TOKEN={TELEGRAM}" in (tmp_path / "mcp-secrets" / "lemida.env").read_text(encoding="utf-8")


def test_scrub_text_keeps_the_rest_of_the_words() -> None:
    out = scrub_text(f"a {TELEGRAM} b", lambda kind, value: "<X>")
    assert out == "a <X> b"
