"""Pairing a phone: a short one-time code instead of typing the long token on a phone keyboard.

The HUD on a device that has the token asks for a code (`POST /api/pair`, with the token); the phone sends it
back (`POST /api/pair/claim`, no token) and gets the token, which it keeps like a typed one. A code is six
digits, lives five minutes and works once. Wrong codes count against everyone: after MAX_FAILURES within the
window, claims are refused until the window ends, so guessing a million codes is out of reach. The Brain is
only reachable from the user's own Tailscale devices anyway.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Callable
from typing import Final

CODE_SECONDS: Final = 5 * 60
MAX_FAILURES: Final = 10
LOCK_SECONDS: Final = 10 * 60


class PairCodes:
    def __init__(self, token: str, clock: Callable[[], float] = time.time) -> None:
        self._token = token
        self._clock = clock
        self._codes: dict[str, float] = {}  # code -> expiry
        self._failures: list[float] = []
        self._lock = threading.Lock()

    def new_code(self) -> tuple[str, int]:
        """A fresh code and how many seconds it lives. Earlier codes stay valid until they expire."""
        with self._lock:
            now = self._clock()
            self._codes = {c: e for c, e in self._codes.items() if e > now}
            code = f"{secrets.randbelow(1_000_000):06d}"
            self._codes[code] = now + CODE_SECONDS
            return code, CODE_SECONDS

    def locked(self) -> bool:
        with self._lock:
            return self._locked(self._clock())

    def _locked(self, now: float) -> bool:
        self._failures = [t for t in self._failures if t > now - LOCK_SECONDS]
        return len(self._failures) >= MAX_FAILURES

    def claim(self, code: str) -> str | None:
        """The token for a valid code (which is then used up), else None; None too while locked."""
        with self._lock:
            now = self._clock()
            if self._locked(now):
                return None
            expiry = self._codes.pop(code.strip(), None)
            if expiry is None or expiry <= now:
                self._failures.append(now)
                return None
            return self._token
