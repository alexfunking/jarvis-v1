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


def test_job_finder_data_moves_both_ways_in_pages(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from jobfinder.models import Job
    from jobfinder.storage import JobStore

    def job(job_id: str) -> Job:
        return Job(source="greenhouse", slug="acme", job_id=job_id, company="Acme", title="Engineer",
                   location="Tel Aviv", url=f"https://example.test/{job_id}", description_text="Build.")

    desktop_jobs = sync.JobFinderData.at(tmp_path / "desktop-jf")
    laptop_jobs = sync.JobFinderData.at(tmp_path / "laptop-jf")
    seen = datetime(2026, 11, 30, 7, 0, tzinfo=UTC)
    store = JobStore.open(desktop_jobs.db)
    store.record_board("greenhouse", "acme", [job(str(i)) for i in range(sync.JOBS_PAGE + 3)], seen)  # > one page
    store.mark_digest_sent(["greenhouse:acme:1"], seen)
    store.close()
    store = JobStore.open(laptop_jobs.db)
    store.save_digest_answer("greenhouse:acme:2", "applied", seen)
    store.close()

    desktop, laptop = ConversationStore(origin="desktop"), ConversationStore(origin="laptop")
    to_laptop = _over(TestClient(sync.build_sync_app(laptop, SYNC, "laptop", laptop_jobs)))
    to_desktop = _over(TestClient(sync.build_sync_app(desktop, SYNC, "desktop", desktop_jobs)))
    laptop_client = sync.SyncClient(PEER, SYNC, "laptop", laptop, tmp_path / "l.json", http=to_desktop,
                                    jobs=laptop_jobs)
    first = laptop_client.sync_once()
    # In: 503 jobs and one digest send. Out: the laptop's answer, plus a one-time echo of what it just pulled
    # (job-finder rows carry event times, not a local change mark); the desktop merges the echo as no change.
    assert first.ok and first.jobs_in == sync.JOBS_PAGE + 3 + 1 and first.jobs_out == sync.JOBS_PAGE + 3 + 1 + 1
    store = JobStore.open(laptop_jobs.db)
    assert store.count() == sync.JOBS_PAGE + 3 and store.digest_sent_keys() == {"greenhouse:acme:1"}
    store.close()
    store = JobStore.open(desktop_jobs.db)
    assert store.digest_answers() == {"greenhouse:acme:2": "applied"}  # the laptop's answer reached the desktop
    store.close()
    again = laptop_client.sync_once()
    assert again.ok and again.jobs_in == 0 and again.jobs_out == 0
    assert sync.SyncState.load(tmp_path / "l.json").jobs_pull["jobs"]  # cursors kept per collection
    desktop_client = sync.SyncClient(PEER, SYNC, "desktop", desktop, tmp_path / "d.json", http=to_laptop,
                                     jobs=desktop_jobs)
    assert desktop_client.sync_once().ok


def test_a_peer_without_job_finder_sync_is_skipped(tmp_path: Path) -> None:
    mine = sync.JobFinderData.at(tmp_path / "jf")
    old_peer = _over(TestClient(sync.build_sync_app(ConversationStore(), SYNC, "laptop")))  # no job-finder data
    client = sync.SyncClient(PEER, SYNC, "desktop", ConversationStore(), tmp_path / "s.json", http=old_peer, jobs=mine)
    result = client.sync_once()
    assert result.ok and result.jobs_in == 0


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


def test_job_pages_are_small_and_a_cut_connection_is_retried_once(tmp_path: Path) -> None:
    calls: list[str] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if len(calls) == 1:
            raise httpx.ReadError("[WinError 10054] connection reset")
        return httpx.Response(200, json={"ok": True})

    client = sync.SyncClient(PEER, SYNC, "laptop", ConversationStore(origin="laptop"), tmp_path / "s.json",
                             http=httpx.Client(transport=httpx.MockTransport(flaky)))
    answer = client._retrying(lambda: client._http.get(PEER + "/sync/v1/hello"))
    assert answer.status_code == 200 and len(calls) == 2
    always_down = sync.SyncClient(PEER, SYNC, "laptop", ConversationStore(origin="laptop"), tmp_path / "t.json",
                                  http=httpx.Client(transport=httpx.MockTransport(
                                      lambda r: (_ for _ in ()).throw(httpx.ReadError("reset")))))
    with pytest.raises(httpx.ReadError):
        always_down._retrying(lambda: always_down._http.get(PEER + "/sync/v1/hello"))
    assert sync.CLIENT_JOBS_PAGE <= 100 < sync.JOBS_PAGE
