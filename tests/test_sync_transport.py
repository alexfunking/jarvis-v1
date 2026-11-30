"""N7 step 3: the sync listener and client between two computers, in memory (an injected transport)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_brain import TOKEN

from jarvis.brain import sync
from jarvis.brain.config import ConfigError, Settings
from jarvis.brain.conversations import ConversationStore, Turn

SYNC = "s" * 32
PEER = "http://testserver"


def _over(app_client: TestClient) -> httpx.Client:
    """An httpx client whose requests go to the app in `app_client` (the peer's sync listener)."""
    def forward(request: httpx.Request) -> httpx.Response:
        answer = app_client.request(request.method, request.url.path, params=dict(request.url.params),
                                    headers=dict(request.headers), content=request.content)
        return httpx.Response(answer.status_code, content=answer.content, headers=dict(answer.headers))

    return httpx.Client(transport=httpx.MockTransport(forward))


def _pair(tmp_path: Path) -> tuple[ConversationStore, ConversationStore, sync.SyncClient, sync.SyncClient]:
    desktop, laptop = ConversationStore(origin="desktop"), ConversationStore(origin="laptop")
    to_laptop = _over(TestClient(sync.build_sync_app(laptop, SYNC, "laptop")))
    to_desktop = _over(TestClient(sync.build_sync_app(desktop, SYNC, "desktop")))
    desktop_client = sync.SyncClient(PEER, SYNC, "desktop", desktop, tmp_path / "d.json", http=to_laptop)
    laptop_client = sync.SyncClient(PEER, SYNC, "laptop", laptop, tmp_path / "l.json", http=to_desktop)
    return desktop, laptop, desktop_client, laptop_client


def _ask(store: ConversationStore, chat_id: str | None, text: str, at: float) -> str:
    chat_id = chat_id or store.create(text).id
    store.add_exchange(chat_id, Turn("user", text, at), Turn("jarvis", "re " + text, at + 0.5), "")
    return chat_id


def test_a_chat_moves_both_ways_and_continues_on_the_other_computer(tmp_path: Path) -> None:
    desktop, laptop, desktop_client, laptop_client = _pair(tmp_path)
    chat = _ask(desktop, None, "plan my week", 10.0)
    first = desktop_client.sync_once()
    assert first.ok and first.pushed == 1 and laptop.get(chat) is not None
    _ask(laptop, chat, "and the weekend?", 20.0)  # continued on the laptop
    back = laptop_client.sync_once()
    assert back.ok and back.pushed == 1
    merged = desktop.get(chat)
    assert merged is not None and [t.text for t in merged.turns][-2:] == ["and the weekend?", "re and the weekend?"]
    assert [t.origin for t in merged.turns] == ["desktop", "desktop", "laptop", "laptop"]


def test_a_second_sync_carries_nothing(tmp_path: Path) -> None:
    desktop, _laptop, desktop_client, laptop_client = _pair(tmp_path)
    _ask(desktop, None, "hi", 10.0)
    desktop_client.sync_once()
    laptop_client.sync_once()
    again = desktop_client.sync_once()
    assert again.ok and again.pulled == 0 and again.pushed == 0  # cursors moved; nothing echoes


def test_a_delete_reaches_the_other_computer(tmp_path: Path) -> None:
    desktop, laptop, desktop_client, laptop_client = _pair(tmp_path)
    chat = _ask(desktop, None, "private", 10.0)
    desktop_client.sync_once()
    assert laptop.delete(chat)
    laptop_client.sync_once()
    assert desktop.get(chat) is None


def test_the_peer_off_is_quiet_and_changes_nothing(tmp_path: Path) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    store = ConversationStore(origin="desktop")
    _ask(store, None, "hi", 10.0)
    client = sync.SyncClient(PEER, SYNC, "desktop", store, tmp_path / "s.json",
                             http=httpx.Client(transport=httpx.MockTransport(down)))
    result = client.sync_once()
    assert not result.reachable and not result.ok and not (tmp_path / "s.json").exists()


def test_every_sync_route_needs_the_sync_token(tmp_path: Path) -> None:
    client = TestClient(sync.build_sync_app(ConversationStore(), SYNC, "laptop"))
    for bad in ({}, {"Authorization": f"Bearer {TOKEN}"}):  # none, or the HUD's token
        assert client.get("/sync/v1/hello", headers=bad).status_code == 401
        assert client.get("/sync/v1/changes", headers=bad).status_code == 401
        assert client.post("/sync/v1/changes", headers=bad, json={"origin": "desktop", "conversations": []}).status_code == 401
    good = {"Authorization": f"Bearer {SYNC}"}
    assert client.get("/sync/v1/hello", headers=good).json() == {"origin": "laptop", "version": sync.VERSION}
    assert client.post("/sync/v1/changes", headers=good, json={"origin": "laptop", "conversations": []}).status_code == 409
    assert client.get("/api/status", headers=good).status_code == 404  # the sync listener serves nothing else


def test_a_wrong_token_or_same_origin_fails_without_moving_cursors(tmp_path: Path) -> None:
    store = ConversationStore(origin="desktop")
    wrong = sync.SyncClient(PEER, "x" * 32, "desktop", store, tmp_path / "s.json",
                            http=_over(TestClient(sync.build_sync_app(ConversationStore(), SYNC, "laptop"))))
    result = wrong.sync_once()
    assert result.reachable and not result.ok and "401" in result.reason and not (tmp_path / "s.json").exists()
    itself = sync.SyncClient(PEER, SYNC, "desktop", store, tmp_path / "s.json",
                             http=_over(TestClient(sync.build_sync_app(ConversationStore(), SYNC, "desktop"))))
    assert "same JARVIS_ORIGIN" in itself.sync_once().reason


def _env(tmp_path: Path, text: str) -> Path:
    env = tmp_path / ".env"
    env.write_text(f"JARVIS_TOKEN={TOKEN}\n{text}", encoding="utf-8")
    return env


def test_sync_settings(tmp_path: Path) -> None:
    on = Settings.load(_env(tmp_path, f"JARVIS_ORIGIN=laptop\nJARVIS_SYNC_HOST=100.82.64.30\n"
                                      f"JARVIS_PEER_URL=http://100.84.238.110:8710/\nJARVIS_SYNC_TOKEN={SYNC}\n"), {})
    assert on.sync and on.origin == "laptop" and on.peer_url == "http://100.84.238.110:8710" and on.sync_port == 8710
    assert not Settings.load(_env(tmp_path, ""), {}).sync
    for bad in ("JARVIS_SYNC_HOST=0.0.0.0\n", "JARVIS_SYNC_TOKEN=short\n", f"JARVIS_SYNC_TOKEN={TOKEN}\n",
                "JARVIS_ORIGIN=phone\n"):
        with pytest.raises(ConfigError):
            Settings.load(_env(tmp_path, bad), {})
