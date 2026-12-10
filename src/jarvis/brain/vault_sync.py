"""Vault sync: both computers see the same notes and the same Jarvis memory, without anyone pressing anything.

The Obsidian vault is a git repository with a GitHub remote, and Jarvis's memory (`02_Projects/Jarvis/Memory`), skills
and the study plan live in it. The Obsidian Git plugin backs it up only while Obsidian is open, so for days neither
computer pushed and the two drifted apart. The Brain now does it on a timer, on each computer:

    commit what changed here  ->  fetch  ->  merge what the other computer pushed  ->  push

Never lost, never forced: no reset, no force push, no deleted files. Notes (`*.md`) merge with git's `union` driver
(`.gitattributes`, written here when missing), which keeps the lines of both sides and never leaves conflict markers.
Anything else that truly conflicts (the study plan JSON, say) keeps this computer's version and saves the other
computer's next to it as `<name>.conflict-<date>.<ext>`, so a person or Jarvis can reconcile it. An offline computer
just tries again later; a merge or an Obsidian git operation in progress is left alone.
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
from typing import Final

from jarvis.brain import status
from jarvis.brain.updater import Done

EVERY_SECONDS: Final = 180
FIRST_AFTER_SECONDS: Final = 25  # let the Brain finish starting
NETWORK_SECONDS: Final = 180
LOCAL_SECONDS: Final = 90
ATTRIBUTES: Final = (
    "# Jarvis vault sync: two computers may edit the same note. For text notes keep the lines of both sides (no\n"
    "# conflict markers, nothing lost). Added by the Jarvis Brain.\n"
    "*.md merge=union\n"
)
IN_PROGRESS: Final = ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "index.lock")

GitRunner = Callable[[Sequence[str], Path], Done]


def run_git(args: Sequence[str], cwd: Path) -> Done:
    """`git <args>` in `cwd`, never asking for a password or opening an editor."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never", "GIT_EDITOR": "true"}
    network = bool(args) and args[0] in ("fetch", "push")
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False, env=env,
                              timeout=NETWORK_SECONDS if network else LOCAL_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        return Done(-1, type(exc).__name__)
    return Done(done.returncode, (done.stdout + done.stderr).decode("utf-8", errors="replace"))


@dataclass(frozen=True, slots=True)
class VaultSyncResult:
    state: str  # synced, nothing, offline, conflict, busy, error, off
    at: float = 0.0
    committed: int = 0  # files committed here
    pulled: int = 0  # commits taken from the other computer
    pushed: int = 0  # commits sent to it
    conflicts: tuple[str, ...] = ()  # notes whose other version was saved as a .conflict- copy
    detail: str = ""

    def to_json(self) -> dict[str, object]:
        return {"state": self.state, "at": self.at, "committed": self.committed, "pulled": self.pulled,
                "pushed": self.pushed, "conflicts": list(self.conflicts), "detail": self.detail}


@dataclass
class VaultSync:
    vault: Path
    origin: str
    runner: GitRunner = run_git
    clock: Callable[[], float] = time.time
    notify: Callable[[str, str], None] | None = None  # (key, text): a person should look at this
    last: VaultSyncResult | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def _git(self, *args: str) -> Done:
        return self.runner(args, self.vault)

    def _identity(self, *args: str) -> Done:
        return self._git("-c", f"user.name=Jarvis ({self.origin})", "-c", "user.email=jarvis@localhost", *args)

    def sync(self) -> VaultSyncResult:
        """One round. Only one runs at a time (the timer and the API)."""
        with self._lock:
            self.last = self._sync()
            if self.last.conflicts and self.notify is not None:
                names = ", ".join(Path(c).name for c in self.last.conflicts[:4])
                self.notify("vault-conflict", f"Vault sync: both computers changed {names} in ways that could not "
                                              f"merge. This computer's version stays and the other is saved beside "
                                              f"it as a .conflict- copy in the vault.")
            return self.last

    # ---- one round ------------------------------------------------------------------------------------------
    def _sync(self) -> VaultSyncResult:
        now = self.clock()
        if not (self.vault / ".git").exists():
            return VaultSyncResult("off", now, detail="the vault is not a git repository")
        for name in IN_PROGRESS:
            if (self.vault / ".git" / name).exists():
                return VaultSyncResult("busy", now, detail=f"a git operation is in progress here ({name})")
        self._write_attributes()
        committed = self._commit_local()
        if self._git("fetch", "--quiet").code != 0:
            return VaultSyncResult("offline", now, committed=committed, detail="cannot reach the remote")
        upstream = self._git("rev-parse", "--abbrev-ref", "@{u}")
        if upstream.code != 0:
            return VaultSyncResult("error", now, committed=committed, detail="the vault branch follows no upstream")
        ahead, behind = self._counts()
        pulled = 0
        conflicts: tuple[str, ...] = ()
        if behind:
            # The merge commit needs a name and email too: a computer without a global git identity refused it.
            merged = self._identity("merge", "--no-edit", "@{u}")
            if merged.code != 0:
                resolved = self._resolve_conflicts()
                if resolved is None or self._identity("commit", "--no-edit", "-q").code != 0:
                    self._git("merge", "--abort")
                    return VaultSyncResult("error", now, committed=committed, detail="the merge could not be finished")
                conflicts = tuple(resolved)
            pulled = behind
        ahead, _ = self._counts()
        if ahead and self._git("push", "--quiet").code != 0:
            return VaultSyncResult("error", now, committed=committed, pulled=pulled, conflicts=conflicts,
                                   detail="the push was refused; trying again next time")
        state = "conflict" if conflicts else "synced" if (committed or pulled or ahead) else "nothing"
        return VaultSyncResult(state, now, committed=committed, pulled=pulled, pushed=ahead, conflicts=conflicts)

    def _write_attributes(self) -> None:
        path = self.vault / ".gitattributes"
        try:
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            if "*.md merge=union" not in text:
                path.write_text(text + ("\n" if text and not text.endswith("\n") else "") + ATTRIBUTES, encoding="utf-8")
        except OSError:
            pass  # the sync still works; notes then conflict like any file

    def _commit_local(self) -> int:
        """Commit every change here; the number of files, 0 when nothing changed."""
        changed = [line for line in self._git("status", "--porcelain").out.splitlines() if line.strip()]
        if not changed:
            return 0
        self._git("add", "-A")
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.clock()))
        done = self._identity("commit", "-q", "-m", f"vault sync ({self.origin}): {len(changed)} file(s), {stamp}")
        return len(changed) if done.code == 0 else 0

    def _counts(self) -> tuple[int, int]:
        done = self._git("rev-list", "--left-right", "--count", "HEAD...@{u}")
        parts = done.out.split()
        if done.code != 0 or len(parts) != 2:
            return 0, 0
        return int(parts[0]), int(parts[1])

    def _resolve_conflicts(self) -> list[str] | None:
        """Keep this computer's file, save the other's beside it. None when the conflicts cannot be read."""
        listed = self._git("diff", "-z", "--name-only", "--diff-filter=U")
        if listed.code != 0:
            return None
        paths = [p for p in listed.out.split("\0") if p]
        stamp = time.strftime("%Y%m%d-%H%M", time.localtime(self.clock()))
        for rel in paths:
            target = self.vault / rel
            if self._git("checkout", "--theirs", "--", rel).code == 0:  # theirs exists: keep a copy of it
                try:
                    copy = target.with_name(f"{target.stem}.conflict-{stamp}{target.suffix}")
                    copy.write_bytes(target.read_bytes())
                except OSError:
                    pass
            if self._git("checkout", "--ours", "--", rel).code != 0:  # deleted here, changed there: keep the change
                self._git("checkout", "--theirs", "--", rel)
            self._git("add", "--", rel)
        return paths

    # ---- the timer ------------------------------------------------------------------------------------------
    def forever(self, every: float = EVERY_SECONDS) -> None:
        time.sleep(FIRST_AFTER_SECONDS)
        while True:
            try:
                self.sync()
            except Exception as exc:  # noqa: BLE001 - the thread must outlive one bad round
                print(f"vault sync failed: {type(exc).__name__}", file=sys.stderr)
            time.sleep(every)


def vault_sync_check(result: VaultSyncResult | None) -> status.Check:
    """The Systems panel row."""
    if result is None:
        return status.Check("Vault sync", True, "starting")
    when = time.strftime("%H:%M", time.localtime(result.at))
    if result.state == "offline":
        return status.Check("Vault sync", True, f"{when} · offline, will retry")
    if result.state in ("error", "busy"):
        return status.Check("Vault sync", result.state == "busy", f"{when} · {result.detail}")
    if result.state == "conflict":
        return status.Check("Vault sync", False, f"{when} · {len(result.conflicts)} note(s) kept both versions")
    if result.state == "off":
        return status.Check("Vault sync", True, "off")
    if result.state == "nothing":
        return status.Check("Vault sync", True, f"{when} · up to date")
    return status.Check("Vault sync", True, f"{when} · in {result.pulled}, out {result.pushed}")
