"""Remote update (sync listener and the app's peer routes): the other computer asks this one to update, and sees
the outcome. The start is a fixed task; nothing from the request reaches a command."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from test_brain import TOKEN

from jarvis.brain import status, sync, tasks
from jarvis.brain.app import create_app
from jarvis.brain.conversations import ConversationStore

SYNC = "s" * 40
AUTH = {"Authorization": f"Bearer {SYNC}"}


def test_the_update_route_needs_the_sync_token_and_starts_the_task(tmp_path: Path) -> None:
    started: list[bool] = []
    client = TestClient(sync.build_sync_app(ConversationStore(), SYNC, "desktop",
                                            start_update=lambda: started.append(True) or True,
                                            update_status=lambda: {"state": "updated"}))
    assert client.post("/sync/v1/update").status_code == 401
    assert client.post("/sync/v1/update", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 401
    assert client.post("/sync/v1/update", headers=AUTH).json() == {"started": True, "origin": "desktop"}
    assert started == [True]
    assert client.get("/sync/v1/update", headers=AUTH).json() == {"state": "updated"}


def test_an_update_route_with_no_updates_here_says_so() -> None:
    client = TestClient(sync.build_sync_app(ConversationStore(), SYNC, "desktop"))
    assert client.post("/sync/v1/update", headers=AUTH).status_code == 404
    assert client.get("/sync/v1/update", headers=AUTH).json()["state"] == "none"


def test_the_status_file_is_read_and_a_bad_one_is_none(tmp_path: Path) -> None:
    path = tmp_path / sync.UPDATE_STATUS
    assert sync.read_update_status(path)["state"] == "none"
    path.write_text(json.dumps({"state": "failed", "detail": "tests"}), encoding="utf-8")
    assert sync.read_update_status(path) == {"state": "failed", "detail": "tests"}
    path.write_text("not json", encoding="utf-8")
    assert sync.read_update_status(path)["state"] == "none"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"state": "updated"}).encode())  # as PowerShell 5 writes it
    assert sync.read_update_status(path) == {"state": "updated"}


def test_the_app_asks_the_other_computer_and_shows_its_state() -> None:
    client = TestClient(create_app(
        TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
        tasks.TaskQueue(_Agent(), ConversationStore()),
        update_peer=lambda: {"started": True, "origin": "laptop"},
        update_peer_state=lambda: {"state": "current", "detail": "already up to date"}))
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert client.post("/api/peer/update").status_code == 401
    assert client.post("/api/peer/update", headers=headers).json() == {"started": True, "origin": "laptop"}
    assert client.get("/api/peer/update", headers=headers).json()["state"] == "current"


def test_an_unreachable_peer_is_said_plainly() -> None:
    client = TestClient(create_app(
        TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
        tasks.TaskQueue(_Agent(), ConversationStore()),
        update_peer=lambda: None, update_peer_state=lambda: None))
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert client.post("/api/peer/update", headers=headers).json()["started"] is False
    assert client.get("/api/peer/update", headers=headers).json()["state"] == "unknown"


class _Agent(tasks.Agent):  # the minimal agent the queue needs; these tests never run a request
    def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> tasks.RunResult:
        raise AssertionError("not used")

    def review(self, prompt: str) -> tasks.RunResult:
        raise AssertionError("not used")
