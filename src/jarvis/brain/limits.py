"""When Claude stops answering: the subscription's usage limit, or a login that no longer works (Worker Plan R2).

A failed `claude -p` run says why in its text. A usage limit puts Claude on hold until it resets (the time in
the message when there is one, else an hour); meanwhile requests go to Gemini or the local model, marked as
such, and come back to Claude by themselves. A broken login cannot fix itself, so it only becomes an alert.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Final

LIMIT: Final = "limit"
AUTH: Final = "auth"
DEFAULT_HOLD_SECONDS: Final = 60 * 60
MAX_HOLD_SECONDS: Final = 7 * 24 * 60 * 60

LIMIT_RE: Final = re.compile(
    r"\b(?:usage|session|weekly|5-hour|five-hour|rate)\s+limit\b|\blimit\s+(?:reached|exceeded)\b|"
    r"\bout of (?:extra )?usage\b", re.IGNORECASE)
AUTH_RE: Final = re.compile(
    r"invalid api key|authentication_error|oauth token (?:has )?(?:expired|revoked|is invalid)|"
    r"please run /login|not logged in|invalid bearer token|\b401\b.*unauthori[sz]ed|unauthori[sz]ed.*\b401\b",
    re.IGNORECASE)
EPOCH_RE: Final = re.compile(r"\|(\d{10})\b")  # "Claude AI usage limit reached|1764601200"
RESET_RE: Final = re.compile(r"\bresets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.IGNORECASE)


def classify(answer: str, ok: bool) -> str | None:
    """LIMIT, AUTH or None for an ordinary answer or failure."""
    if ok:
        return None
    if LIMIT_RE.search(answer):
        return LIMIT
    if AUTH_RE.search(answer):
        return AUTH
    return None


def reset_at(text: str, now: datetime) -> float:
    """When the limit in `text` resets, as a timestamp; an hour from now when the text does not say."""
    if (match := EPOCH_RE.search(text)) is not None:
        at = float(match.group(1))
        if now.timestamp() < at < now.timestamp() + MAX_HOLD_SECONDS:
            return at
    if (match := RESET_RE.search(text)) is not None:
        hour, minute = int(match.group(1)), int(match.group(2) or 0)
        half = (match.group(3) or "").lower()
        if half == "pm" and hour < 12:
            hour += 12
        elif half == "am" and hour == 12:
            hour = 0
        if hour < 24 and minute < 60:
            candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)
            return candidate.timestamp()
    return now.timestamp() + DEFAULT_HOLD_SECONDS


class ClaudeHold:
    """Whether Claude is on hold for a usage limit, and until when."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._until = 0.0
        self._lock = threading.Lock()

    def hold(self, text: str) -> float:
        until = reset_at(text, datetime.fromtimestamp(self._clock()).astimezone())
        with self._lock:
            self._until = max(self._until, until)
            return self._until

    def active(self) -> bool:
        with self._lock:
            return self._clock() < self._until

    @property
    def until(self) -> float:
        with self._lock:
            return self._until
