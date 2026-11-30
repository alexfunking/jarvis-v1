"""N7 step 4: one run per day for the daily tasks across both computers (daily.py, daily_cli.py)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_brain import TOKEN
from test_sync_transport import PEER, SYNC, _over

from jarvis.brain import daily, daily_cli, sync
from jarvis.brain.conversations import ConversationStore

DAY = "2026-12-01"


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_an_ok_run_blocks_everyone_and_a_failed_one_blocks_nobody() -> None:
    clock = Clock()
    markers = daily.DailyMarkers(None, "desktop", clock)
    markers.claim(DAY, "jobfinder")
    assert markers.blocker(DAY, "jobfinder", "desktop") is None  # its own live claim does not stop a retry
    assert markers.blocker(DAY, "jobfinder", "laptop") is not None  # but the laptop waits
    markers.finish(DAY, "jobfinder", ok=False)
    assert markers.blocker(DAY, "jobfinder", "laptop") is None  # a failed run blocks nobody
    markers.claim(DAY, "jobfinder")
    markers.finish(DAY, "jobfinder", ok=True)
    assert markers.blocker(DAY, "jobfinder", "desktop") is not None and markers.blocker(DAY, "jobfinder", "laptop")
    assert markers.blocker("2026-12-02", "jobfinder", "laptop") is None  # tomorrow is a new day


def test_a_claim_that_never_finished_goes_stale() -> None:
    clock = Clock()
    markers = daily.DailyMarkers(None, "desktop", clock)
    markers.claim(DAY, "brief")
    clock.now += daily.CLAIM_STALE_SECONDS + 1
    assert markers.blocker(DAY, "brief", "laptop") is None


def test_markers_merge_by_the_latest_event_and_survive_a_restart(tmp_path: Path) -> None:
    clock = Clock()
    desktop = daily.DailyMarkers(tmp_path / "d.json", "desktop", clock)
    desktop.claim(DAY, "jobfinder")
    laptop = daily.DailyMarkers(None, "laptop", clock)
    changes, _ = desktop.changes_since(0.0)
    assert laptop.apply_remote(changes) == 1 and laptop.apply_remote(changes) == 0
    clock.now += 60
    desktop.finish(DAY, "jobfinder", ok=True)
    later, _ = desktop.changes_since(0.0)
    assert laptop.apply_remote(later) == 1 and laptop.blocker(DAY, "jobfinder", "laptop") is not None
    assert daily.DailyMarkers(tmp_path / "d.json", "desktop", clock).today("jobfinder", DAY)[0].ok is True


class FakePeer:
    def __init__(self, answer: bool | None) -> None:
        self.answer, self.synced, self.asked = answer, 0, 0

    def sync_once(self) -> object:
        self.synced += 1
        return None

    def request_claim(self, day: str, task: str) -> bool | None:
        self.asked += 1
        return self.answer


def test_the_coordinator_syncs_then_asks_and_runs_when_the_peer_is_off() -> None:
    for answer, granted in ((True, True), (False, False), (None, True)):
        peer = FakePeer(answer)
        coordinator = daily.DailyCoordinator(daily.DailyMarkers(None, "laptop"), peer, today=lambda: DAY)
        result = coordinator.claim("jobfinder")
        assert result.granted is granted and peer.synced == 1 and peer.asked == 1
    alone = daily.DailyCoordinator(daily.DailyMarkers(None, "desktop"), None, today=lambda: DAY)
    assert alone.claim("brief").granted
    alone.done("brief", ok=True)
    assert not alone.claim("brief").granted  # already ran ok today
    with pytest.raises(ValueError):
        alone.claim("rm -rf")


def test_two_computers_never_both_run_the_task(tmp_path: Path) -> None:
    desktop_markers = daily.DailyMarkers(None, "desktop")
    laptop_markers = daily.DailyMarkers(None, "laptop")
    to_desktop = _over(TestClient(sync.build_sync_app(ConversationStore(origin="desktop"), SYNC, "desktop",
                                                      markers=desktop_markers)))
    to_laptop = _over(TestClient(sync.build_sync_app(ConversationStore(origin="laptop"), SYNC, "laptop",
                                                     markers=laptop_markers)))
    laptop_peer = sync.SyncClient(PEER, SYNC, "laptop", ConversationStore(origin="laptop"), tmp_path / "l.json",
                                  http=to_desktop, markers=laptop_markers)
    desktop_peer = sync.SyncClient(PEER, SYNC, "desktop", ConversationStore(origin="desktop"), tmp_path / "d.json",
                                   http=to_laptop, markers=desktop_markers)
    laptop = daily.DailyCoordinator(laptop_markers, laptop_peer, today=lambda: DAY)
    desktop = daily.DailyCoordinator(desktop_markers, desktop_peer, today=lambda: DAY)
    assert laptop.claim("jobfinder").granted  # first to ask
    assert not desktop.claim("jobfinder").granted  # the laptop holds it
    laptop.done("jobfinder", ok=False)
    laptop_peer.sync_once()
    assert desktop.claim("jobfinder").granted  # a failed run frees the task for a retry
    desktop.done("jobfinder", ok=True)
    desktop_peer.sync_once()
    assert not laptop.claim("jobfinder").granted  # done ok today


def _env(tmp_path: Path) -> Path:
    env = tmp_path / ".env"
    env.write_text(f"JARVIS_TOKEN={TOKEN}\n", encoding="utf-8")
    return env


def _brain(answer: httpx.Response | Exception) -> httpx.Client:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.Client(transport=httpx.MockTransport(handle))


def test_the_cli_exit_codes(tmp_path: Path) -> None:
    env = _env(tmp_path)
    granted = _brain(httpx.Response(200, json={"granted": True, "reason": "claimed"}))
    refused = _brain(httpx.Response(200, json={"granted": False, "reason": "the desktop already ran it ok today"}))
    down = _brain(httpx.ConnectError("refused"))
    assert daily_cli.run(["claim", "jobfinder"], granted, env) == 0
    assert daily_cli.run(["claim", "jobfinder"], refused, env) == daily_cli.SKIP
    assert daily_cli.run(["claim", "jobfinder"], down, env) == 0  # no Jarvis: the scan still runs
    assert daily_cli.run(["done", "jobfinder", "ok"], granted, env) == 0
    assert daily_cli.run(["claim"], granted, env) == 2


def test_the_brain_api_for_claims() -> None:
    from test_brain import EchoAgent

    from jarvis.brain import status
    from jarvis.brain.app import create_app
    from jarvis.brain.tasks import TaskQueue

    coordinator = daily.DailyCoordinator(daily.DailyMarkers(None, "desktop"), None, today=lambda: DAY)
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   TaskQueue(EchoAgent(), ConversationStore()), daily_tasks=coordinator))
    auth = {"Authorization": f"Bearer {TOKEN}"}
    assert client.post("/api/daily/claim", json={"task": "jobfinder"}).status_code == 401
    assert client.post("/api/daily/claim", json={"task": "jobfinder"}, headers=auth).json()["granted"] is True
    assert client.post("/api/daily/done", json={"task": "jobfinder", "ok": True}, headers=auth).json() == {"recorded": True}
    second = client.post("/api/daily/claim", json={"task": "jobfinder"}, headers=auth).json()
    assert second["granted"] is False and "already ran it ok" in second["reason"]
    assert client.post("/api/daily/claim", json={"task": "nope"}, headers=auth).status_code == 400
    assert json.dumps(second)  # plain JSON, no data
