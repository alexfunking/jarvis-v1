"""Self-update (Worker Plan R2): new commits on the branch this checkout follows reach the running Brain.

Every CHECK_SECONDS: `git fetch`, and when the upstream is strictly ahead (a fast-forward), the tree has no local
changes and no request is running, the Brain takes the request lock and updates:

    git merge --ff-only @{u}  ->  uv sync  ->  pytest

Tests pass: the Brain says so and exits; scripts/brain.ps1 starts it again within 30 s on the new code.
Anything fails: back to the old commit (`git reset --hard <old>`, `uv sync`), one message, and that upstream
commit is not tried again. A checkout that is ahead of its upstream (work not pushed yet) is left alone; one
that diverged, or has local changes, says so once.

`JARVIS_AUTOUPDATE=0` turns it off. Commands run through `Runner` so tests use canned results.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

from jarvis.brain.watchdog import Alerts

CHECK_SECONDS: Final = 30 * 60
GIT_SECONDS: Final = 120
SYNC_SECONDS: Final = 600
TEST_SECONDS: Final = 900
BLOCKED: Final = "update-blocked"


class Exclusive(Protocol):
    def acquire(self, blocking: bool = True) -> bool: ...

    def release(self) -> None: ...


@dataclass(frozen=True, slots=True)
class Done:
    code: int
    out: str


Runner = Callable[[Sequence[str], Path, int], Done]


def run(args: Sequence[str], cwd: Path, timeout: int) -> Done:
    try:
        done = subprocess.run(list(args), cwd=cwd, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return Done(-1, type(exc).__name__)
    return Done(done.returncode, (done.stdout + done.stderr).decode("utf-8", errors="replace"))


@dataclass
class Outcome:
    state: str  # "current", "ahead", "blocked", "busy", "updated", "failed", "skipped", "error"
    detail: str = ""


@dataclass
class Updater:
    repo: Path
    lock: Exclusive  # TaskQueue.request_lock: taken whole while updating, so no request runs
    alerts: Alerts
    runner: Runner = run
    exit: Callable[[], None] = field(default=lambda: os._exit(0))
    uv: str = "uv"
    _bad: str = ""  # an upstream commit whose update failed; not tried again

    def _git(self, *args: str) -> Done:
        return self.runner(["git", *args], self.repo, GIT_SECONDS)

    def _rev(self, ref: str) -> str:
        done = self._git("rev-parse", ref)
        return done.out.strip() if done.code == 0 else ""

    def check(self) -> Outcome:
        if self._git("fetch", "--quiet").code != 0:
            return Outcome("error", "git fetch failed")  # offline: try again later, quietly
        head, upstream = self._rev("HEAD"), self._rev("@{u}")
        if not head or not upstream:
            return Outcome("error", "no upstream branch")
        if head == upstream or self._git("merge-base", "--is-ancestor", upstream, "HEAD").code == 0:
            self.alerts.clear(BLOCKED, "Self-update can run again.")
            return Outcome("current" if head == upstream else "ahead")  # ahead: local commits not pushed yet
        if self._git("merge-base", "--is-ancestor", "HEAD", upstream).code != 0:
            self.alerts.problem(BLOCKED, "Self-update is stuck: this computer's Jarvis code and GitHub's have "
                                         "diverged. Merge them by hand.")
            return Outcome("blocked", "diverged")
        if upstream == self._bad:
            return Outcome("skipped", "this update failed before")
        status = self._git("status", "--porcelain", "--untracked-files=no")
        if status.code != 0 or status.out.strip():
            self.alerts.problem(BLOCKED, "Self-update is waiting: this computer has uncommitted changes in Jarvis.")
            return Outcome("blocked", "local changes")
        if not self.lock.acquire(blocking=False):
            return Outcome("busy")
        try:
            return self._update(head, upstream)
        finally:
            self.lock.release()

    def _update(self, old: str, new: str) -> Outcome:
        subject = self._git("log", "-1", "--format=%s", new).out.strip()[:120]
        steps: list[tuple[str, Callable[[], Done]]] = [
            ("git merge", lambda: self._git("merge", "--ff-only", "--quiet", new)),
            ("uv sync", lambda: self.runner([self.uv, "sync", "--quiet"], self.repo, SYNC_SECONDS)),
            ("tests", lambda: self.runner([self.uv, "run", "--no-sync", "pytest", "-q", "-x", "-p", "no:cacheprovider"],
                                          self.repo, TEST_SECONDS)),
        ]
        for name, step in steps:
            done = step()
            if done.code != 0:
                self._git("reset", "--hard", "--quiet", old)
                self.runner([self.uv, "sync", "--quiet"], self.repo, SYNC_SECONDS)
                self._bad = new
                tail = " ".join(done.out.strip().splitlines()[-3:])[:300]
                self.alerts.event("update-failed", f"Self-update to {new[:7]} ({subject}) failed at {name}, so I stayed on "
                                          f"{old[:7]}. {tail}")
                return Outcome("failed", name)
        self.alerts.clear(BLOCKED, "Self-update can run again.")
        self.alerts.event("update-done", f"Updated to {new[:7]}: {subject}. Restarting.", mark="🔄")
        self.exit()  # scripts/brain.ps1 starts the new code
        return Outcome("updated", new)

    def forever(self, every: float = CHECK_SECONDS) -> None:
        while True:
            time.sleep(every)
            try:
                self.check()
            except Exception as exc:  # noqa: BLE001 - the thread must outlive one bad check
                print(f"self-update check failed: {type(exc).__name__}", file=sys.stderr)
