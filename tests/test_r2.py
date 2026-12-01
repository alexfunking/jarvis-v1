"""Reliability (Worker Plan R2): the usage-limit fallback, the watchdog's alerts and the self-update."""

from __future__ import annotations

import threading
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from jarvis.brain import limits, updater, watchdog
from jarvis.brain.conversations import ConversationStore, Turn
from jarvis.brain.sync import SyncResult
from jarvis.brain.tasks import RunResult, TaskQueue

LIMIT_TEXT = "Claude AI usage limit reached|1764601200"
NOW = datetime(2026, 12, 1, 10, 0).astimezone()


# ---- limits ------------------------------------------------------------------------------------------------------
def test_limit_and_login_failures_are_told_apart() -> None:
    assert limits.classify(LIMIT_TEXT, ok=False) == limits.LIMIT
    assert limits.classify("You've hit your 5-hour limit · resets 3pm", ok=False) == limits.LIMIT
    assert limits.classify("Invalid API key · Please run /login", ok=False) == limits.AUTH
    assert limits.classify("OAuth token has expired", ok=False) == limits.AUTH
    assert limits.classify("No answer within 10 minutes", ok=False) is None
    assert limits.classify("I explained the usage limit to you", ok=True) is None  # an answer, not a failure


def test_the_reset_time_comes_from_the_message() -> None:
    epoch = int(NOW.timestamp()) + 7200
    assert limits.reset_at(f"usage limit reached|{epoch}", NOW) == epoch
    three_pm = NOW.replace(hour=15, minute=0).timestamp()
    assert limits.reset_at("5-hour limit reached · resets 3pm", NOW) == three_pm
    assert limits.reset_at("limit reached, resets at 9:30", NOW) == NOW.replace(hour=9, minute=30).timestamp() + 86400
    assert limits.reset_at("usage limit reached", NOW) == NOW.timestamp() + limits.DEFAULT_HOLD_SECONDS


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class ClaudeAgent:
    def __init__(self, answers: list[RunResult]) -> None:
        self.answers = answers
        self.asked = 0

    def route(self, prompt: str, local: bool = False) -> str:
        return "sonnet"

    def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
        self.asked += 1
        return self.answers.pop(0)

    def review(self, prompt: str) -> RunResult:
        return RunResult("", True)


class OtherModel:
    def __init__(self, up: bool = True) -> None:
        self.up = up
        self.asked = 0

    def available(self) -> bool:
        return self.up

    def chat(self, prompt: str, history: Sequence[Turn]) -> RunResult:
        self.asked += 1
        return RunResult("gemini says hi", True)


def _queue(agent: ClaudeAgent, gemini: OtherModel | None, clock: Clock) -> tuple[TaskQueue, list[tuple[str, str]]]:
    told: list[tuple[str, str]] = []
    queue = TaskQueue(agent, ConversationStore(), clock=clock, gemini=gemini, hold=limits.ClaudeHold(clock))
    queue.notify = lambda key, text: told.append((key, text))
    return queue, told


def _ask(queue: TaskQueue, prompt: str = "/sonnet plan my week") -> str:
    task = queue.submit(prompt, start=False)
    assert task is not None
    queue.run(task.id)
    done = queue.get(task.id)
    assert done is not None
    return done.answer


def test_a_usage_limit_moves_requests_to_gemini_until_it_resets() -> None:
    clock = Clock(NOW.timestamp())
    agent = ClaudeAgent([RunResult("usage limit reached", False), RunResult("claude is back", True)])
    gemini = OtherModel()
    queue, told = _queue(agent, gemini, clock)
    answer = _ask(queue)
    assert answer.startswith("(Claude's usage limit until 11:00, so gemini answered this one.)")
    assert answer.endswith("gemini says hi") and [k for k, _ in told] == ["claude-limit"]
    _ask(queue)  # still on hold: Claude is not even asked
    assert agent.asked == 1 and gemini.asked == 2
    clock.now += limits.DEFAULT_HOLD_SECONDS + 1
    assert _ask(queue) == "claude is back" and agent.asked == 2


def test_without_a_fallback_the_limit_is_said_and_shown() -> None:
    clock = Clock(NOW.timestamp())
    queue, told = _queue(ClaudeAgent([RunResult("usage limit reached", False)]), OtherModel(up=False), clock)
    assert _ask(queue) == "usage limit reached"
    assert "no Gemini or local model" in told[0][1]


def test_a_broken_login_is_an_alert() -> None:
    queue, told = _queue(ClaudeAgent([RunResult("Invalid API key · Please run /login", False)]), None,
                         Clock(NOW.timestamp()))
    _ask(queue)
    assert told[0][0] == "claude-auth" and "setup-token" in told[0][1]


# ---- alerts ------------------------------------------------------------------------------------------------------
def _alerts(tmp_path: Path, clock: Clock) -> tuple[watchdog.Alerts, list[str]]:
    sent: list[str] = []
    return watchdog.Alerts(sent.append, tmp_path / "watchdog.json", clock), sent


def test_a_problem_is_said_after_its_grace_once_a_day_and_when_over(tmp_path: Path) -> None:
    clock = Clock(1000.0)
    alerts, sent = _alerts(tmp_path, clock)
    alerts.problem("sync", "Sync fails.", grace=600)
    assert sent == []  # within the grace
    clock.now += 601
    alerts.problem("sync", "Sync fails.", grace=600)
    alerts.problem("sync", "Sync fails.", grace=600)
    assert sent == ["⚠️ Sync fails."]
    again, sent_again = _alerts(tmp_path, clock)  # a restart remembers it was said
    again.problem("sync", "Sync fails.", grace=600)
    assert sent_again == []
    clock.now += watchdog.REMIND_SECONDS
    again.problem("sync", "Sync fails.", grace=600)
    again.clear("sync", "Sync works.")
    again.clear("sync", "Sync works.")
    assert sent_again == ["⚠️ Still: Sync fails.", "✅ Sync works."]


def test_a_problem_never_said_clears_quietly_and_events_are_rate_limited(tmp_path: Path) -> None:
    clock = Clock(1000.0)
    alerts, sent = _alerts(tmp_path, clock)
    alerts.problem("sync", "x", grace=600)
    alerts.clear("sync", "fine")
    alerts.event("claude-limit", "Limit.")
    alerts.event("claude-limit", "Limit.")
    clock.now += watchdog.EVENT_QUIET_SECONDS
    alerts.event("claude-limit", "Limit.")
    assert sent == ["⚠️ Limit.", "⚠️ Limit."]


def test_a_failed_send_is_tried_again_next_time(tmp_path: Path) -> None:
    sent: list[str] = []

    def flaky(text: str) -> None:
        if not sent:
            sent.append("failed")
            raise OSError("offline")
        sent.append(text)

    alerts = watchdog.Alerts(flaky, None, Clock(1000.0))
    alerts.problem("k", "Down.")
    alerts.problem("k", "Down.")
    assert sent == ["failed", "⚠️ Down."]


def test_the_watchdog_checks_sync_and_the_daily_run(tmp_path: Path) -> None:
    clock = Clock(1000.0)
    alerts, sent = _alerts(tmp_path, clock)
    last = [SyncResult(1000.0, reachable=False, ok=False, reason="peer off")]
    daily = [False]
    now = [NOW.replace(hour=11)]
    dog = watchdog.Watchdog(alerts, last_sync=lambda: last[0], daily_ok_today=lambda: daily[0],
                            now=lambda: now[0])
    dog.check()
    assert sent == []  # the other computer off, and before noon
    last[0] = SyncResult(1000.0, reachable=True, ok=False, reason="401 from the peer")
    now[0] = NOW.replace(hour=13)
    dog.check()
    clock.now += watchdog.SYNC_GRACE_SECONDS
    dog.check()
    assert sent == ["⚠️ The daily job-finder run has not finished ok today on either computer.",
                    "⚠️ Syncing with the other computer fails: 401 from the peer."]
    last[0] = SyncResult(clock.now, reachable=True, ok=True)
    daily[0] = True
    dog.check()
    assert sent[2:] == ["✅ Syncing with the other computer works again.", "✅ The daily job-finder run finished ok."]
    quiet = watchdog.Watchdog(alerts, daily_ok_today=lambda: False, speaks=lambda: False, now=lambda: now[0])
    quiet.check()  # the other computer reads Telegram, so it speaks for the daily run
    assert len(sent) == 4


# ---- self-update ---------------------------------------------------------------------------------------------------
class Git:
    """Canned answers for the updater's commands, by their first words."""

    def __init__(self, head: str = "aaa", upstream: str = "bbb", ahead: bool = False, behind: bool = True,
                 dirty: bool = False, fail: str = "") -> None:
        self.head, self.upstream, self.ahead, self.behind, self.dirty, self.fail = head, upstream, ahead, behind, \
            dirty, fail
        self.ran: list[str] = []

    def __call__(self, args: Sequence[str], cwd: Path, timeout: int) -> updater.Done:
        line = " ".join(args)
        self.ran.append(line)
        if line == "git rev-parse HEAD":
            return updater.Done(0, self.head + "\n")
        if line == "git rev-parse @{u}":
            return updater.Done(0, self.upstream + "\n")
        if line.startswith("git merge-base --is-ancestor"):
            upstream_in_head = args[-2] == self.upstream
            return updater.Done(0 if (self.ahead if upstream_in_head else self.behind) else 1, "")
        if line.startswith("git status"):
            return updater.Done(0, " M src/x.py\n" if self.dirty else "")
        if line.startswith("git log"):
            return updater.Done(0, "Faster replies\n")
        if self.fail and self.fail in line:
            return updater.Done(1, "1 failed, 168 passed")
        return updater.Done(0, "")


def _updater(tmp_path: Path, git: Git) -> tuple[updater.Updater, list[str], list[int]]:
    sent: list[str] = []
    exits: list[int] = []
    alerts = watchdog.Alerts(sent.append, None, Clock(1000.0))
    return updater.Updater(tmp_path, threading.Lock(), alerts, runner=git, exit=lambda: exits.append(1)), sent, exits


def test_an_update_merges_syncs_tests_and_restarts(tmp_path: Path) -> None:
    git = Git()
    up, sent, exits = _updater(tmp_path, git)
    assert up.check().state == "updated"
    assert "git merge --ff-only --quiet bbb" in git.ran and "uv sync --quiet" in git.ran
    assert any(line.startswith("uv run --no-sync pytest") for line in git.ran)
    assert sent == ["🔄 Updated to bbb: Faster replies. Restarting."] and exits == [1]


def test_failed_tests_roll_back_and_that_update_is_not_tried_again(tmp_path: Path) -> None:
    git = Git(fail="pytest")
    up, sent, exits = _updater(tmp_path, git)
    outcome = up.check()
    assert outcome.state == "failed" and outcome.detail == "tests" and exits == []
    assert "git reset --hard --quiet aaa" in git.ran
    assert "failed at tests, so I stayed on aaa" in sent[0] and "1 failed" in sent[0]
    assert up.check().state == "skipped"


def test_no_update_when_current_ahead_busy_dirty_or_diverged(tmp_path: Path) -> None:
    assert _updater(tmp_path, Git(upstream="aaa"))[0].check().state == "current"
    up, sent, _ = _updater(tmp_path, Git(ahead=True))
    assert up.check().state == "ahead" and sent == []  # unpushed work here is not a problem
    busy, _, _ = _updater(tmp_path, Git())
    busy.lock.acquire()
    assert busy.check().state == "busy"
    dirty, sent, _ = _updater(tmp_path, Git(dirty=True))
    assert dirty.check().detail == "local changes" and "uncommitted changes" in sent[0]
    diverged, sent, _ = _updater(tmp_path, Git(behind=False))
    assert diverged.check().detail == "diverged" and "diverged" in sent[0]
    offline = Git()
    offline.fail = "fetch"
    assert _updater(tmp_path, offline)[0].check().state == "error"
