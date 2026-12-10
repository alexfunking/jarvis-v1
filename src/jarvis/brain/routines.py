"""Routines (Worker Plan stage P): things Jarvis does at a set time without being asked.

The user says it in plain words ("every Sunday at 9 plan my week", "remind me on Thursday at 10 to call Uri");
Jarvis turns that into a routine with the `schedule` tool on the Brain's own MCP server (approve_mcp.py), which
posts it here. A routine is:
- a reminder: its text is sent to Telegram as it is, with no model;
- a task: its text runs as a request to Jarvis, and the answer is sent to Telegram (changes in it still wait for
  an approval).
It runs once (a date and a time) or every week on some days (every day = all seven).

Routines sync between the computers like the chats (`/sync/v1/routines`: per routine the latest update wins, a
cancel is a tombstone). Each occurrence runs once across both: the scheduler claims it as a daily task named
`routine:<id>@HH:MM` for that day (daily.py), so the other computer, when it answers, refuses a second run.
An occurrence missed while both computers were off still runs when one starts, within MISSED_REMIND for a
reminder (marked late) and MISSED_TASK for a task; older ones are skipped.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Final, Protocol

REMIND: Final = "remind"
TASK: Final = "task"
KINDS: Final = (REMIND, TASK)
QUIET: Final = "NO_CHANGE"  # a task's whole answer when it has nothing to tell: it is not sent to Telegram
DAY_NAMES: Final = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TIME_RE: Final = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DATE_RE: Final = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_TEXT: Final = 1000
MAX_ROUTINES: Final = 100
MISSED_REMIND: Final = timedelta(hours=12)
MISSED_TASK: Final = timedelta(hours=6)
LATE: Final = timedelta(minutes=3)
TICK_SECONDS: Final = 30
TASK_WAIT_SECONDS: Final = 70 * 60
CLAIM_PREFIX: Final = "routine:"


@dataclass(frozen=True, slots=True)
class Routine:
    id: str
    origin: str
    kind: str
    text: str
    time: str  # HH:MM, local
    days: tuple[int, ...] = ()  # 0 = Monday … 6 = Sunday; empty for a one-off
    date: str = ""  # YYYY-MM-DD for a one-off
    created: float = 0.0
    updated: float = 0.0
    cancelled: bool = False
    done: bool = False  # a one-off that ran
    changed: float = 0.0  # this computer's clock at the last change (the sync cursor); never synced

    @property
    def active(self) -> bool:
        return not self.cancelled and not self.done

    def when(self) -> str:
        if not self.days:
            return f"on {self.date} at {self.time}"
        if len(self.days) == 7:
            return f"every day at {self.time}"
        return f"every {', '.join(DAY_NAMES[d].capitalize() for d in self.days)} at {self.time}"

    def describe(self) -> str:
        what = "remind" if self.kind == REMIND else "do"
        return f"{self.id} · {what} {self.when()}: {self.text}"

    def to_sync(self) -> dict[str, object]:
        data = asdict(self)
        del data["changed"]
        data["days"] = list(self.days)
        return data

    def to_json(self) -> dict[str, object]:
        return {**self.to_sync(), "when": self.when(), "active": self.active}


def routine_from(data: Mapping[str, object]) -> Routine:
    days = data.get("days") or []
    return Routine(
        id=str(data["id"]), origin=str(data["origin"]), kind=str(data["kind"]), text=str(data["text"])[:MAX_TEXT],
        time=str(data["time"]), days=tuple(sorted({int(d) for d in days if isinstance(d, int) and 0 <= d <= 6}))
        if isinstance(days, list) else (),
        date=str(data.get("date") or ""), created=float(data.get("created") or 0.0),  # type: ignore[arg-type]
        updated=float(data.get("updated") or 0.0), cancelled=bool(data.get("cancelled")),  # type: ignore[arg-type]
        done=bool(data.get("done")))


def parse_days(text: str) -> tuple[int, ...] | str:
    """"mon,thu" / "daily" / "weekdays" -> day numbers; a string says what is wrong."""
    words = [w.strip().lower()[:3] for w in re.split(r"[,\s]+", text.strip()) if w.strip()]
    if not words:
        return ()
    if words in (["dai"], ["eve"], ["all"]):
        return tuple(range(7))
    days: set[int] = set()
    for word in words:
        if word not in DAY_NAMES:
            return f"unknown day {word!r}: use mon, tue, wed, thu, fri, sat, sun or daily"
        days.add(DAY_NAMES.index(word))
    return tuple(sorted(days))


def check(kind: str, text: str, at: str, days: str, on: str, today: date) -> tuple[tuple[int, ...], str] | str:
    """(days, date) for a valid request, or what is wrong with it (said back to Jarvis to fix)."""
    if kind not in KINDS:
        return "kind must be remind (send the text) or task (run it as a request)"
    if not text.strip() or len(text) > MAX_TEXT:
        return f"the text must be 1 to {MAX_TEXT} characters"
    if not TIME_RE.match(at):
        return "time must be HH:MM, 24-hour, local time"
    parsed = parse_days(days)
    if isinstance(parsed, str):
        return parsed
    if parsed and on:
        return "give either days (repeating) or date (once), not both"
    if not parsed:
        if not DATE_RE.match(on):
            return "give days (like mon,thu or daily) or a date YYYY-MM-DD"
        try:
            when = date.fromisoformat(on)
        except ValueError:
            return "date must be a real day, YYYY-MM-DD"
        if when < today:
            return "that date is in the past"
    return parsed, on if not parsed else ""


def occurrence(routine: Routine, now: datetime) -> datetime | None:
    """The latest time the routine was due at or before `now`, within its missed window; None when none is."""
    if not routine.active:
        return None
    hour, minute = (int(p) for p in routine.time.split(":"))
    window = MISSED_REMIND if routine.kind == REMIND else MISSED_TASK
    created = datetime.fromtimestamp(routine.created).astimezone() if routine.created else None
    candidates: list[datetime] = []
    if routine.days:
        for back in (0, 1):
            day = now.date() - timedelta(days=back)
            if day.weekday() in routine.days:
                candidates.append(now.replace(year=day.year, month=day.month, day=day.day, hour=hour, minute=minute,
                                              second=0, microsecond=0))
    elif routine.date:
        day = date.fromisoformat(routine.date)
        candidates.append(now.replace(year=day.year, month=day.month, day=day.day, hour=hour, minute=minute,
                                      second=0, microsecond=0))
    for when in candidates:  # today first
        if when <= now and now - when <= window and (created is None or when >= created - timedelta(minutes=1)):
            return when
    return None


def claim_name(routine: Routine, when: datetime) -> str:
    return f"{CLAIM_PREFIX}{routine.id}@{when:%H:%M}"


class RoutineStore:
    """The routines, kept in one JSON file; changes carry this computer's clock for sync."""

    def __init__(self, path: Path | None, origin: str, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self.origin = origin
        self._clock = clock
        self._lock = threading.Lock()
        self._last = 0.0
        self._items: dict[str, Routine] = {}
        if path is not None and path.exists():
            try:
                for record in json.loads(path.read_text(encoding="utf-8")):
                    routine = replace(routine_from(record), changed=float(record.get("changed", 0.0)))
                    self._items[routine.id] = routine
                    self._last = max(self._last, routine.changed)
            except (OSError, ValueError, KeyError, TypeError):
                self._items = {}

    def _now(self) -> float:
        self._last = max(self._clock(), self._last + 1e-6)
        return self._last

    def _save(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps([{**r.to_sync(), "changed": r.changed} for r in self._items.values()]),
                       encoding="utf-8")
        tmp.replace(self._path)

    def add(self, kind: str, text: str, at: str, days: tuple[int, ...], on: str) -> Routine | str:
        with self._lock:
            if sum(1 for r in self._items.values() if r.active) >= MAX_ROUTINES:
                return f"there are already {MAX_ROUTINES} routines; cancel some first"
            now = self._clock()
            routine = Routine(uuid.uuid4().hex[:8], self.origin, kind, text.strip(), at, days, on, now, now,
                              changed=self._now())
            self._items[routine.id] = routine
            self._save()
            return routine

    def _update(self, routine_id: str, **fields: object) -> Routine | None:
        with self._lock:
            found = self._items.get(routine_id)
            if found is None:
                return None
            changed = replace(found, **fields, updated=self._clock(), changed=self._now())  # type: ignore[arg-type]
            self._items[routine_id] = changed
            self._save()
            return changed

    def cancel(self, routine_id: str) -> Routine | None:
        found = self.get(routine_id)
        return None if found is None or found.cancelled else self._update(routine_id, cancelled=True)

    def mark_done(self, routine_id: str) -> Routine | None:
        return self._update(routine_id, done=True)

    def get(self, routine_id: str) -> Routine | None:
        with self._lock:
            return self._items.get(routine_id)

    def active(self) -> list[Routine]:
        with self._lock:
            return sorted((r for r in self._items.values() if r.active), key=lambda r: r.created)

    # ---- sync --------------------------------------------------------------------------------------------------
    def changes_since(self, cursor: float) -> tuple[list[dict[str, object]], float]:
        with self._lock:
            changed = [r for r in self._items.values() if r.changed > cursor]
            new_cursor = max([cursor, *(r.changed for r in changed)])
        return [r.to_sync() for r in changed], new_cursor

    def apply_remote(self, records: Iterable[Mapping[str, object]]) -> int:
        """Per routine, the later update wins; at a tie a cancel or a done wins."""
        count = 0
        with self._lock:
            for record in records:
                try:
                    theirs = routine_from(record)
                except (KeyError, TypeError, ValueError):
                    continue
                if theirs.kind not in KINDS or not TIME_RE.match(theirs.time):
                    continue
                mine = self._items.get(theirs.id)
                if mine is not None and (mine.updated, mine.cancelled, mine.done) >= \
                        (theirs.updated, theirs.cancelled, theirs.done):
                    continue
                self._items[theirs.id] = replace(theirs, changed=self._now())
                count += 1
            if count:
                self._save()
        return count


class Claims(Protocol):
    """daily.DailyCoordinator, seen from here."""

    def claim(self, task: str, day: str | None = None) -> object: ...

    def done(self, task: str, ok: bool, day: str | None = None) -> object: ...


class Requests(Protocol):
    """tasks.TaskQueue, seen from here."""

    def submit(self, prompt: str, conversation_id: str | None = None, start: bool = True) -> object: ...

    def get(self, task_id: str) -> object: ...


@dataclass
class Scheduler:
    store: RoutineStore
    claims: Claims
    send: Callable[[str], None]  # to Telegram
    run_task: Callable[[str], tuple[bool, str]]  # a task routine's text -> (ok, answer)
    now: Callable[[], datetime] = lambda: datetime.now().astimezone()
    background: bool = True  # False in tests: occurrences run inline

    def tick(self) -> list[str]:
        """Start every occurrence that is due and not run by either computer; returns their claim names."""
        started: list[str] = []
        now = self.now()
        for routine in self.store.active():
            when = occurrence(routine, now)
            if when is None:
                continue
            name, day = claim_name(routine, when), when.date().isoformat()
            result = self.claims.claim(name, day)
            if not getattr(result, "granted", False):
                continue
            started.append(name)
            late = now - when > LATE
            if self.background:
                threading.Thread(target=self._run, args=(routine, name, day, late), daemon=True).start()
            else:
                self._run(routine, name, day, late)
        return started

    def _run(self, routine: Routine, name: str, day: str, late: bool) -> None:
        ok = False
        try:
            if routine.kind == REMIND:
                self.send(f"⏰ {routine.text}" + (" (late: both computers were off)" if late else ""))
                ok = True
            else:
                ok, answer = self.run_task(routine.text)
                # A task that found nothing to report answers exactly QUIET: it is done, and nothing is sent.
                if answer.strip() != QUIET:
                    self.send(f"🗓 {routine.text}\n\n{answer}")
        except Exception as exc:  # noqa: BLE001 - one bad routine must not stop the others
            print(f"routine {routine.id} failed: {type(exc).__name__}", file=sys.stderr)
        finally:
            self.claims.done(name, ok, day)
            if ok and not routine.days:
                self.store.mark_done(routine.id)

    def forever(self, every: float = TICK_SECONDS) -> None:
        while True:
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the thread must outlive one bad tick
                print(f"routines tick failed: {type(exc).__name__}", file=sys.stderr)
            time.sleep(every)


def run_and_wait(queue: Requests, text: str, wait: float = TASK_WAIT_SECONDS,
                 sleep: Callable[[float], None] = time.sleep) -> tuple[bool, str]:
    """Run a task routine's text as a request in a chat of its own and wait for the answer."""
    task = queue.submit(text)
    task_id = getattr(task, "id", None)
    if task_id is None:
        return False, "The request could not start."
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        current = queue.get(task_id)
        state = getattr(current, "state", "")
        if state in ("done", "failed"):
            return state == "done", str(getattr(current, "answer", "")) or "Done."
        sleep(2.0)
    return False, f"Still running after {int(wait // 60)} minutes; the answer will be in the HUD."


def listing(routines: Iterable[Routine]) -> str:
    lines = [r.describe() for r in routines]
    return "\n".join(lines) if lines else "No routines."
