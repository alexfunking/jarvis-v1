"""The watchdog inside the Brain (Worker Plan R2): one Telegram message when something breaks, one when it is back.

Every CHECK_SECONDS it looks at what can break while the Brain itself runs:
- sync: the other computer answers but syncing with it has failed for SYNC_GRACE_SECONDS (an other computer that
  is off is normal and says nothing);
- the daily job-finder run: by DAILY_DEADLINE no computer finished it ok today (checked only where job-finder is
  set up, and only by the computer that reads Telegram, so the message comes once);
Requests add one-off events: Claude's usage limit, a broken Claude login (tasks.TaskQueue.notify).

A problem is said once when it starts (after its grace), again once a day while it lasts, and once more when it
is over. The state lives in data/watchdog.json so a restart does not repeat a message. A Brain that is down
cannot say so; scripts/watchdog.ps1, a separate scheduled task, covers that.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, Protocol

CHECK_SECONDS: Final = 5 * 60
REMIND_SECONDS: Final = 24 * 60 * 60
EVENT_QUIET_SECONDS: Final = 60 * 60  # the same one-off event is said at most once an hour
SYNC_GRACE_SECONDS: Final = 30 * 60
DAILY_DEADLINE: Final = (12, 0)

Send = Callable[[str], None]


class Alerts:
    """Problems that are on now, kept in a file; `send` delivers the text (Telegram)."""

    def __init__(self, send: Send, path: Path | None, clock: Callable[[], float] = time.time) -> None:
        self._send = send
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, float | str]] = {}
        if path is not None and path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                self._state = {str(k): dict(v) for k, v in loaded.items() if isinstance(v, dict)}
            except (OSError, ValueError, AttributeError):
                self._state = {}

    def _save(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, indent=2), encoding="utf-8")
        tmp.replace(self._path)

    def _deliver(self, text: str) -> bool:
        try:
            self._send(text)
            return True
        except Exception as exc:  # noqa: BLE001 - the watchdog must outlive a failed message
            print(f"watchdog: could not send an alert ({type(exc).__name__})", file=sys.stderr)
            return False

    def problem(self, key: str, text: str, grace: float = 0.0) -> None:
        """`key` is wrong now. Said once it has lasted `grace` seconds, then once a day."""
        now = self._clock()
        with self._lock:
            entry = self._state.setdefault(key, {"since": now, "sent": 0.0, "text": text})
            entry["text"] = text
            since, sent = float(entry["since"]), float(entry["sent"])
            due = (not sent and now - since >= grace) or (sent and now - sent >= REMIND_SECONDS)
            if due and self._deliver(("⚠️ Still: " if sent else "⚠️ ") + text):
                entry["sent"] = now
            self._save()

    def clear(self, key: str, text: str) -> None:
        """`key` is fine now; says `text` only when its problem had been said."""
        with self._lock:
            entry = self._state.pop(key, None)
            if entry is None:
                return
            if float(entry.get("sent", 0.0)):
                self._deliver("✅ " + text)
            self._save()

    def event(self, key: str, text: str, mark: str = "⚠️") -> None:
        """A one-off happening (a usage limit, a failed login): said at most once an hour per key."""
        now = self._clock()
        with self._lock:
            entry = self._state.get(f"event:{key}")
            if entry is not None and now - float(entry.get("sent", 0.0)) < EVENT_QUIET_SECONDS:
                return
            if self._deliver(f"{mark} {text}"):
                self._state[f"event:{key}"] = {"since": now, "sent": now, "text": text}
                self._save()

    def forget(self, stale: Callable[[str], bool]) -> None:
        """Drop problems that no longer apply (yesterday's daily run) without a message."""
        with self._lock:
            keys = [k for k in self._state if stale(k)]
            for key in keys:
                del self._state[key]
            if keys:
                self._save()

    def active(self) -> dict[str, str]:
        with self._lock:
            return {k: str(v.get("text", "")) for k, v in self._state.items() if not k.startswith("event:")}


class SyncState(Protocol):
    @property
    def reachable(self) -> bool: ...

    @property
    def ok(self) -> bool: ...

    @property
    def reason(self) -> str: ...


@dataclass
class Watchdog:
    alerts: Alerts
    last_sync: Callable[[], SyncState | None] = lambda: None
    daily_ok_today: Callable[[], bool] | None = None  # None where job-finder is not set up
    speaks: Callable[[], bool] = lambda: True  # this computer reads Telegram (so the other one stays quiet)
    now: Callable[[], datetime] = lambda: datetime.now().astimezone()

    def check(self) -> None:
        last = self.last_sync()
        if last is not None and last.reachable and not last.ok:
            self.alerts.problem("sync", f"Syncing with the other computer fails: {last.reason}.",
                                grace=SYNC_GRACE_SECONDS)
        elif last is not None and last.ok:
            self.alerts.clear("sync", "Syncing with the other computer works again.")
        if self.daily_ok_today is not None and self.speaks():
            now = self.now()
            today = f"daily:{now.date().isoformat()}"
            self.alerts.forget(lambda key: key.startswith("daily:") and key != today)
            done = self.daily_ok_today()
            if (now.hour, now.minute) >= DAILY_DEADLINE and not done:
                self.alerts.problem(today, "The daily job-finder run has not finished ok today on either computer.")
            elif done:
                self.alerts.clear(today, "The daily job-finder run finished ok.")

    def forever(self, every: float = CHECK_SECONDS) -> None:
        while True:
            time.sleep(every)
            try:
                self.check()
            except Exception as exc:  # noqa: BLE001 - the thread must outlive one bad check
                print(f"watchdog check failed: {type(exc).__name__}", file=sys.stderr)
