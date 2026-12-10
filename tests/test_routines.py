"""Stage P: routines (a reminder or a task at a set time, once across both computers) and /bg requests."""

from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent
from test_sync_transport import PEER, SYNC, _over
from test_telegram import ME, FakeBot, text_update

from jarvis.brain import approvals, daily, routines, status, sync, tasks
from jarvis.brain.app import create_app
from jarvis.brain.approve_mcp import brain_route, routines_call, write_config
from jarvis.brain.conversations import ConversationStore
from jarvis.brain.telegram_channel import BotApi, TelegramChannel

AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "s" * 40
ASK = {"Authorization": f"Bearer {SECRET}"}
MONDAY = datetime(2026, 11, 30, 9, 0).astimezone()  # a Monday
TODAY = MONDAY.date()


# ---- what Jarvis asks for ----------------------------------------------------------------------------------------
def test_a_request_is_checked_and_said_back_when_wrong() -> None:
    assert routines.check("remind", "call Uri", "10:00", "", "2026-12-03", TODAY) == ((), "2026-12-03")
    assert routines.check("task", "plan my week", "09:00", "sun", "", TODAY) == ((6,), "")
    assert routines.check("remind", "x", "08:30", "daily", "", TODAY) == (tuple(range(7)), "")
    assert routines.check("remind", "x", "08:30", "Mon, thu", "", TODAY) == ((0, 3), "")
    assert "kind" in str(routines.check("email", "x", "10:00", "daily", "", TODAY))
    assert "HH:MM" in str(routines.check("remind", "x", "9am", "daily", "", TODAY))
    assert "unknown day" in str(routines.check("remind", "x", "09:00", "weekdays", "", TODAY))
    assert "not both" in str(routines.check("remind", "x", "09:00", "mon", "2026-12-03", TODAY))
    assert "past" in str(routines.check("remind", "x", "09:00", "", "2026-11-01", TODAY))
    assert "days" in str(routines.check("remind", "x", "09:00", "", "", TODAY))


def _routine(kind: str = routines.REMIND, at: str = "09:00", days: tuple[int, ...] = (0,), on: str = "",
             created: datetime = MONDAY - timedelta(days=7)) -> routines.Routine:
    return routines.Routine("r1", "laptop", kind, "plan the week", at, days, on, created.timestamp(),
                            created.timestamp())


def test_the_due_occurrence() -> None:
    weekly = _routine()
    assert routines.occurrence(weekly, MONDAY.replace(hour=8, minute=59)) is None  # not yet
    assert routines.occurrence(weekly, MONDAY.replace(hour=9, minute=1)) == MONDAY
    assert routines.occurrence(weekly, MONDAY + timedelta(hours=11)) == MONDAY  # missed, still within 12 h
    assert routines.occurrence(weekly, MONDAY + timedelta(hours=13)) is None  # too old
    tuesday_early = MONDAY + timedelta(hours=20)
    assert routines.occurrence(_routine(kind=routines.TASK), tuesday_early) is None  # tasks wait 6 h only
    once = _routine(days=(), on="2026-12-03", at="10:00")
    assert routines.occurrence(once, datetime(2026, 12, 3, 10, 0).astimezone()) is not None
    assert routines.occurrence(once, datetime(2026, 12, 2, 10, 0).astimezone()) is None
    made_after = _routine(created=MONDAY + timedelta(minutes=30))
    assert routines.occurrence(made_after, MONDAY + timedelta(hours=1)) is None  # set at 9:30 for 9:00: next week
    assert routines.occurrence(_routine(), MONDAY + timedelta(days=1, minutes=1)) is None  # Tuesday: not a day


# ---- the store and its sync ---------------------------------------------------------------------------------------
def test_routines_are_kept_cancelled_and_merged(tmp_path: Path) -> None:
    store = routines.RoutineStore(tmp_path / "routines.json", "laptop")
    added = store.add("remind", "call Uri", "10:00", (), "2026-12-03")
    assert isinstance(added, routines.Routine)
    assert routines.RoutineStore(tmp_path / "routines.json", "laptop").active()[0].id == added.id  # saved
    other = routines.RoutineStore(None, "desktop")
    records, cursor = store.changes_since(0.0)
    assert other.apply_remote(records) == 1 and other.apply_remote(records) == 0
    assert store.cancel(added.id) is not None and store.cancel(added.id) is None
    later, _ = store.changes_since(cursor)
    assert other.apply_remote(later) == 1 and other.active() == []


def test_routines_sync_between_the_two_computers(tmp_path: Path) -> None:
    laptop, desktop = routines.RoutineStore(None, "laptop"), routines.RoutineStore(None, "desktop")
    peer = TestClient(sync.build_sync_app(ConversationStore(origin="desktop"), SYNC, "desktop", routines=desktop))
    client = sync.SyncClient(PEER, SYNC, "laptop", ConversationStore(origin="laptop"), tmp_path / "s.json",
                             http=_over(peer), routines=laptop)
    laptop.add("task", "plan my week", "09:00", (6,), "")
    desktop.add("remind", "gym", "18:00", (0, 2), "")
    assert client.sync_once().ok
    assert sorted(r.text for r in laptop.active()) == sorted(r.text for r in desktop.active()) == ["gym",
                                                                                                    "plan my week"]


# ---- running them ---------------------------------------------------------------------------------------------------
class Peer:
    def __init__(self, grant: bool | None) -> None:
        self.grant = grant

    def sync_once(self) -> object:
        return None

    def request_claim(self, day: str, task: str) -> bool | None:
        return self.grant


def _scheduler(tmp_path: Path, now: datetime, peer: Peer | None = None,
               answer: tuple[bool, str] = (True, "here is your week")
               ) -> tuple[routines.Scheduler, routines.RoutineStore, list[str], list[str]]:
    store = routines.RoutineStore(None, "laptop", clock=lambda: (MONDAY - timedelta(days=7)).timestamp())
    sent: list[str] = []
    ran: list[str] = []

    def run_task(text: str) -> tuple[bool, str]:
        ran.append(text)
        return answer

    claims = daily.DailyCoordinator(daily.DailyMarkers(tmp_path / "daily.json", "laptop"), peer)
    return routines.Scheduler(store, claims, sent.append, run_task, now=lambda: now, background=False), store, \
        sent, ran


def test_a_reminder_is_sent_once(tmp_path: Path) -> None:
    scheduler, store, sent, _ = _scheduler(tmp_path, MONDAY.replace(minute=1))
    store.add("remind", "plan the week", "09:00", (0,), "")
    assert len(scheduler.tick()) == 1
    assert scheduler.tick() == []  # the next tick, 30 s later: already run
    assert sent == ["⏰ plan the week"]


def test_a_missed_reminder_is_marked_late(tmp_path: Path) -> None:
    scheduler, store, sent, _ = _scheduler(tmp_path, MONDAY + timedelta(hours=2))
    store.add("remind", "plan the week", "09:00", (0,), "")
    scheduler.tick()
    assert sent == ["⏰ plan the week (late: both computers were off)"]


def test_a_task_runs_and_its_answer_is_sent_and_a_one_off_ends(tmp_path: Path) -> None:
    scheduler, store, sent, ran = _scheduler(tmp_path, datetime(2026, 12, 3, 10, 0, 30).astimezone())
    added = store.add("task", "summarize my inbox", "10:00", (), "2026-12-03")
    scheduler.tick()
    assert ran == ["summarize my inbox"] and sent == ["🗓 summarize my inbox\n\nhere is your week"]
    assert isinstance(added, routines.Routine)
    found = store.get(added.id)
    assert found is not None and found.done and store.active() == []


def test_a_failed_reminder_is_not_repeated(tmp_path: Path) -> None:
    scheduler, store, _, _ = _scheduler(tmp_path, MONDAY.replace(minute=1))
    tries: list[str] = []

    def broken(text: str) -> None:
        tries.append(text)
        raise OSError("telegram down")

    scheduler.send = broken
    store.add("remind", "plan the week", "09:00", (0,), "")
    scheduler.tick()
    scheduler.tick()
    assert len(tries) == 1  # twice would be worse than once missed


def test_the_other_computer_that_ran_it_wins(tmp_path: Path) -> None:
    scheduler, store, sent, _ = _scheduler(tmp_path, MONDAY.replace(minute=1), peer=Peer(grant=False))
    store.add("remind", "plan the week", "09:00", (0,), "")
    assert scheduler.tick() == [] and sent == []


def test_the_peer_refuses_a_second_claim_of_the_same_occurrence(tmp_path: Path) -> None:
    markers = daily.DailyMarkers(None, "desktop")
    app = TestClient(sync.build_sync_app(ConversationStore(origin="desktop"), SYNC, "desktop", markers=markers))
    body = {"day": "2026-11-30", "task": "routine:r1@09:00", "origin": "laptop"}
    headers = {"Authorization": f"Bearer {SYNC}"}
    assert app.post("/sync/v1/claim", json=body, headers=headers).json()["granted"] is True
    markers.finish("2026-11-30", "routine:r1@09:00", ok=False)  # nothing of the desktop's own
    assert app.post("/sync/v1/claim", json=body, headers=headers).json()["granted"] is False


def test_run_and_wait_returns_the_answer() -> None:
    queue = tasks.TaskQueue(EchoAgent(), ConversationStore())
    ok, answer = routines.run_and_wait(queue, "plan my week", sleep=lambda s: time.sleep(0.01))
    assert ok and answer


# ---- Jarvis's tools and the API ----------------------------------------------------------------------------------
def _client(store: routines.RoutineStore | None) -> TestClient:
    app = create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                     tasks.TaskQueue(EchoAgent(), ConversationStore()), approval_store=approvals.ApprovalStore(),
                     approval_secret=SECRET, routine_store=store)
    return TestClient(app)


def test_jarvis_sets_lists_and_cancels_through_his_tools(tmp_path: Path) -> None:
    store = routines.RoutineStore(None, "laptop")
    client = _client(store)
    url = "/api/routines/tool"
    assert client.post(url, json={"action": "list"}, headers=AUTH).status_code == 401  # the user's token: no
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    text = client.post(url, headers=ASK, json={"action": "add", "kind": "remind", "text": "call Uri",
                                               "time": "10:00", "date": tomorrow}).json()["text"]
    assert text.startswith("Scheduled ") and f"on {tomorrow} at 10:00" in text
    bad = client.post(url, headers=ASK, json={"action": "add", "kind": "remind", "text": "x", "time": "25:00",
                                              "days": "daily"}).json()["text"]
    assert bad.startswith("Not scheduled: time")
    rid = store.active()[0].id
    assert rid in client.post(url, headers=ASK, json={"action": "list"}).json()["text"]
    assert [r["id"] for r in client.get("/api/routines", headers=AUTH).json()] == [rid]
    assert client.post(url, headers=ASK, json={"action": "cancel", "id": rid}).json()["text"].startswith("Cancelled")
    assert client.delete(f"/api/routines/{rid}", headers=AUTH).status_code == 404


def test_the_tools_reach_the_brain_and_report_errors_as_text() -> None:
    assert "changes are off" in routines_call("", "", {"action": "list"})
    ok = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"text": "No routines."})))
    assert routines_call("http://x/api/routines/tool", SECRET, {"action": "list"}, ok) == "No routines."
    assert brain_route("http://127.0.0.1:8700/api/approvals/ask", "/api/routines/tool") == \
        "http://127.0.0.1:8700/api/routines/tool"


def test_with_changes_the_routine_tools_are_allowed(tmp_path: Path) -> None:
    base = write_config(tmp_path / "mcp.json", "http://127.0.0.1:8700/api/approvals/ask", SECRET, "py")
    agent = tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c", instructions="x",
                             approvals_config=base)
    args = agent.ask_args("s", False, "sonnet")
    for tool in approvals.ROUTINE_TOOLS:
        assert tool in args
    assert "schedule tool" in args[args.index("--append-system-prompt") + 1]
    review = agent._args("sonnet", ["--no-session-persistence"], changes=True)
    assert approvals.ROUTINE_TOOLS[0] not in review  # the memory review never schedules


# ---- /bg -------------------------------------------------------------------------------------------------------------
def test_bg_is_a_valid_prefix_and_marks_the_task() -> None:
    assert tasks.split_background("/bg research flights") == (True, "research flights")
    assert tasks.split_background("research /bg") == (False, "research /bg")
    assert tasks.prompt_problem("/bg /opus research") == ""
    assert tasks.prompt_problem("/bg") != ""
    queue = tasks.TaskQueue(EchoAgent(), ConversationStore())
    done: list[tasks.Task] = []
    queue.on_finished = done.append
    task = queue.submit("/bg research flights", start=False)
    assert task is not None and task.background and task.prompt == "research flights"
    queue.run(task.id)
    assert len(done) == 1 and done[0].state == "done"
    plain = queue.submit("hello", start=False)
    assert plain is not None
    queue.run(plain.id)
    assert len(done) == 1  # only background requests report


class LongEcho(EchoAgent):
    def __init__(self) -> None:
        super().__init__()
        self.long_calls = 0

    def ask_long(self, prompt: str, session_id: str, resume: bool, model: str) -> tasks.RunResult:
        self.long_calls += 1
        return self.ask(prompt, session_id, resume, model)


def test_a_background_request_gets_the_long_run() -> None:
    agent = LongEcho()
    queue = tasks.TaskQueue(agent, ConversationStore())
    for prompt in ("/bg /sonnet deep research", "/sonnet quick"):
        task = queue.submit(prompt, start=False)
        assert task is not None
        queue.run(task.id)
    assert agent.long_calls == 1


def test_bg_on_telegram_answers_at_once_and_routines_cancel_by_button(tmp_path: Path) -> None:
    bot = FakeBot()
    api = BotApi("123:abc", httpx.Client(transport=httpx.MockTransport(bot.handle)))
    store = routines.RoutineStore(None, "laptop")
    added = store.add("remind", "gym", "18:00", (0, 2), "")
    assert isinstance(added, routines.Routine)
    queue = tasks.TaskQueue(EchoAgent(), ConversationStore())
    channel = TelegramChannel(api, ME, queue, tmp_path / "t.json", sleep=lambda s: None, background=False,
                              routines=store)
    bot.updates = [text_update(1, "/bg research flights"), text_update(2, "/routines")]
    channel.poll_once()
    assert bot.sent()[0].startswith("On it in the background")
    assert bot.sent()[1] == f"{added.id} · remind every Mon, Wed at 18:00: gym"
    stranger = {"update_id": 3, "callback_query": {"id": "c0", "from": {"id": 999}, "data": f"rt:{added.id}"}}
    press = {"update_id": 4, "callback_query": {"id": "c1", "from": {"id": int(ME)}, "data": f"rt:{added.id}",
                                                "message": {"message_id": 7}}}
    bot.updates = [stranger]
    channel.poll_once()
    assert store.active() != []  # only the user's press counts
    bot.updates = [press]
    channel.poll_once()
    assert store.active() == []
    edits = [p for m, p in bot.calls if m == "editMessageText"]
    assert edits and edits[-1]["text"] == "Cancelled: gym"


def test_a_scheduler_thread_survives_a_bad_tick(tmp_path: Path) -> None:
    scheduler, store, _, _ = _scheduler(tmp_path, MONDAY)

    def boom() -> list[routines.Routine]:
        raise RuntimeError("bad")

    store.active = boom  # type: ignore[method-assign]
    thread = threading.Thread(target=scheduler.forever, args=(0.01,), daemon=True)
    thread.start()
    time.sleep(0.05)
    assert thread.is_alive()


def test_a_task_answering_no_change_sends_nothing(tmp_path: Path) -> None:
    scheduler, store, sent, ran = _scheduler(tmp_path, datetime(2026, 12, 3, 10, 0, 30).astimezone(),
                                             answer=(True, routines.QUIET))
    added = store.add("task", "refresh the study dashboard", "10:00", (), "2026-12-03")
    scheduler.tick()
    assert ran == ["refresh the study dashboard"] and sent == []
    found = store.get(added.id) if isinstance(added, routines.Routine) else None
    assert found is not None and found.done
