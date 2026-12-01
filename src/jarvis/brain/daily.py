"""One run per day for the daily tasks across both computers (N7 step 4, docs/sync.md).

The tasks are job-finder's daily run (`jobfinder`: scan, alerts, extract, digest) and the Jarvis daily brief
(`brief`). Each start is a marker `{day, task, origin, claimed_at, finished_at, ok}`; the markers sync with
the conversations. Before a computer runs a task it claims it:

1. if any computer already finished the task ok today, the claim is refused;
2. if the other computer is reachable, the two sync, then the other one is asked; it refuses when it has an ok
   run or a live claim of its own for that day and task, and otherwise records the claim, so it will not start
   the task itself;
3. if the other computer is off, the claim is granted; its marker reaches the other one at the next sync.

A failed run (ok false) blocks nothing, so the retry at the next start still works. A claim that never finished
for CLAIM_STALE_SECONDS (a crash, a sleep) blocks nothing either. The one double run left is both computers
starting within seconds while unable to reach each other, which is accepted.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import date
from pathlib import Path
from typing import Final, Protocol

TASKS: Final = ("jobfinder", "brief")
ROUTINE_PREFIX: Final = "routine:"  # one occurrence of a routine (routines.py) is claimed like a daily task
CLAIM_STALE_SECONDS: Final = 3 * 60 * 60


@dataclass(frozen=True, slots=True)
class Marker:
    day: str  # YYYY-MM-DD, local to the computer that claimed
    task: str
    origin: str
    claimed_at: float
    finished_at: float | None = None
    ok: bool | None = None
    changed: float = 0.0  # this computer's clock at the last change (the sync cursor); never synced

    @property
    def key(self) -> tuple[str, str, str]:
        return self.day, self.task, self.origin

    def last(self) -> float:
        return max(self.claimed_at, self.finished_at or 0.0)

    def to_sync(self) -> dict[str, object]:
        data = asdict(self)
        del data["changed"]
        return data


def marker_from(data: Mapping[str, object]) -> Marker:
    finished, ok = data.get("finished_at"), data.get("ok")
    return Marker(str(data["day"]), str(data["task"]), str(data["origin"]), float(data["claimed_at"]),  # type: ignore[arg-type]
                  float(finished) if isinstance(finished, (int, float)) else None,
                  ok if isinstance(ok, bool) else None)


class DailyMarkers:
    """The markers, kept in one JSON file; one per (day, task, computer), the latest start wins."""

    def __init__(self, path: Path | None, origin: str, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self.origin = origin
        self._clock = clock
        self._lock = threading.Lock()
        self._clock_last = 0.0
        self._items: dict[tuple[str, str, str], Marker] = {}
        if path is not None and path.exists():
            try:
                for record in json.loads(path.read_text(encoding="utf-8")):
                    marker = replace(marker_from(record), changed=float(record.get("changed", 0.0)))
                    self._items[marker.key] = marker
                    self._clock_last = max(self._clock_last, marker.changed)
            except (OSError, ValueError, KeyError, TypeError):
                self._items = {}

    def _now(self) -> float:
        self._clock_last = max(self._clock(), self._clock_last + 1e-6)
        return self._clock_last

    def _save(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps([asdict(m) for m in self._items.values()]), encoding="utf-8")
        tmp.replace(self._path)

    def blocker(self, day: str, task: str, asking: str) -> Marker | None:
        """The marker that stops `asking` from running the task: an ok run by anyone, or a live claim by the
        other computer. None when the task may run. A routine's occurrence runs at most once: any marker for it,
        by either computer and failed or not, blocks it (a reminder sent twice is worse than one missed)."""
        now = self._clock()
        with self._lock:
            for marker in self._items.values():
                if marker.day != day or marker.task != task:
                    continue
                if marker.ok is True or task.startswith(ROUTINE_PREFIX):
                    return marker
                live = marker.finished_at is None and now - marker.claimed_at < CLAIM_STALE_SECONDS
                if live and marker.origin != asking:
                    return marker
        return None

    def claim(self, day: str, task: str, origin: str | None = None) -> Marker:
        """Record a start (by this computer, or by the other one when it asks to claim)."""
        with self._lock:
            marker = Marker(day, task, origin or self.origin, self._clock(), changed=self._now())
            self._items[marker.key] = marker
            self._save()
        return marker

    def finish(self, day: str, task: str, ok: bool) -> Marker | None:
        with self._lock:
            found = self._items.get((day, task, self.origin))
            if found is None:
                return None
            done = replace(found, finished_at=self._clock(), ok=ok, changed=self._now())
            self._items[done.key] = done
            self._save()
            return done

    def today(self, task: str, day: str) -> list[Marker]:
        with self._lock:
            return [m for m in self._items.values() if m.day == day and m.task == task]

    # ---- sync --------------------------------------------------------------------------------------------------
    def changes_since(self, cursor: float) -> tuple[list[dict[str, object]], float]:
        with self._lock:
            changed = [m for m in self._items.values() if m.changed > cursor]
            new_cursor = max([cursor, *(m.changed for m in changed)])
        return [m.to_sync() for m in changed], new_cursor

    def all_markers(self) -> list[Marker]:
        with self._lock:
            return list(self._items.values())

    def apply_remote(self, records: Iterable[Mapping[str, object]]) -> int:
        """Merge the other computer's markers: per (day, task, computer), the one with the latest event wins."""
        count = 0
        with self._lock:
            for record in records:
                try:
                    theirs = marker_from(record)
                except (KeyError, TypeError, ValueError):
                    continue
                mine = self._items.get(theirs.key)
                if mine is not None and mine.last() >= theirs.last():
                    continue
                self._items[theirs.key] = replace(theirs, changed=self._now())
                count += 1
            if count:
                self._save()
        return count


class Peer(Protocol):
    """The other computer, as sync.SyncClient reaches it."""

    def sync_once(self) -> object: ...

    def request_claim(self, day: str, task: str) -> bool | None: ...


@dataclass(frozen=True, slots=True)
class ClaimResult:
    granted: bool
    reason: str  # for the log and the HUD; never data


def local_day() -> str:
    return date.today().isoformat()


class DailyCoordinator:
    """Claims and reports daily tasks for this computer (see the module docstring for the rules)."""

    def __init__(self, markers: DailyMarkers, peer: Peer | None = None,
                 today: Callable[[], str] = local_day) -> None:
        self.markers = markers
        self._peer = peer
        self._today = today

    def claim(self, task: str, day: str | None = None) -> ClaimResult:
        """`day` defaults to today; a routine's occurrence (routines.py, `routine:<id>@HH:MM`) may be yesterday's."""
        if task not in TASKS and not task.startswith(ROUTINE_PREFIX):
            raise ValueError(f"unknown daily task {task!r}")
        day = day or self._today()
        if (held := self.markers.blocker(day, task, self.markers.origin)) is not None:
            return ClaimResult(False, _why(held))
        if self._peer is not None:
            self._peer.sync_once()  # brings the other computer's markers and job-finder data (digest_sent) first
            if (held := self.markers.blocker(day, task, self.markers.origin)) is not None:
                return ClaimResult(False, _why(held))
            if self._peer.request_claim(day, task) is False:
                return ClaimResult(False, "the other computer is running it or already ran it today")
        self.markers.claim(day, task)
        return ClaimResult(True, "claimed")

    def done(self, task: str, ok: bool, day: str | None = None) -> Marker | None:
        marker = self.markers.finish(day or self._today(), task, ok)
        if self._peer is not None:  # tell the other computer soon, not in five minutes
            threading.Thread(target=self._peer.sync_once, daemon=True).start()
        return marker


def _why(marker: Marker) -> str:
    where = f"the {marker.origin}"
    return f"{where} already ran it ok today" if marker.ok is True else f"{where} is running it now"
