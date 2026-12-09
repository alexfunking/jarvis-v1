"""Autopilot: Jarvis makes ordinary edits and runs ordinary commands without asking about each one.

With autopilot on (`data/autopilot.json`, the HUD's AUTO button, `/autopilot` on Telegram), a permission prompt
that `guard` finds nothing wrong with is allowed at once and logged to `data/autopilot.jsonl` (summary only).
What `guard` names still waits for the user as before: pushing, deleting, discarding work, system settings,
secrets, files outside the home folder, and every other tool (mail, calendar, docs, anything that sends or
publishes). Instead of approving code, the user answers Jarvis's strategy questions (`ask_user`, approvals.py).
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path, PurePath
from typing import Final

FILE_TOOLS: Final = ("Write", "Edit", "NotebookEdit")
SHELL_TOOLS: Final = ("Bash", "PowerShell")

# Commands that still ask on autopilot. Matched case-insensitively anywhere in the command.
GUARDED_COMMANDS: Final = tuple((re.compile(pattern, re.IGNORECASE), why) for pattern, why in (
    (r"\bgit\s+push\b", "pushes to a remote"),
    (r"\bgit\s+reset\s+--hard\b|\bgit\s+clean\b|\bgit\s+checkout\s+(--\s|\.(\s|$))|\bgit\s+restore\b"
     r"|\bgit\s+stash\s+(drop|clear)\b|\bgit\s+filter-branch\b", "discards work"),
    (r"\bgit\s+branch\s+(-d|-D|--delete)\b|\bgit\s+tag\s+-d\b|\bgit\s+worktree\s+remove\b", "deletes a branch"),
    (r"\bgit\s+(rebase|commit\s+--amend)\b|--force\b", "rewrites history"),
    (r"(^|[\s;&|(])(rm|rmdir|rd|del|erase|unlink|shred)\s|Remove-Item|\brmtree\b|os\.remove|\.unlink\(",
     "deletes files"),
    (r"\b(shutdown|powercfg|schtasks|diskpart|bcdedit|netsh|sc\.exe|format\s+[a-z]:)|\breg(\.exe)?\s+(add|delete)\b"
     r"|Set-ExecutionPolicy|Stop-Computer|Restart-Computer|Register-ScheduledTask|Unregister-ScheduledTask",
     "changes system settings"),
    (r"\b(taskkill|Stop-Process|kill)\b|restart_brain|brain\.ps1|open_jarvis", "stops or restarts programs"),
    (r"\b(winget|choco|scoop)\s|npm\s+(i|install)\s+(-g|--global)\b|pip\s+install\s+--user\b",
     "installs software system-wide"),
    (r"\bcurl\b.*\s(-X\s*(POST|PUT|PATCH|DELETE)|-d|--data\S*|-F|--form|-T|--upload-file)\b"
     r"|Invoke-(WebRequest|RestMethod)\b.*-Method\s+(Post|Put|Patch|Delete)|\b(scp|sftp|ftp|ssh|rsync)\s",
     "sends data out"),
    (r"\bgh\s+(pr|issue|release|repo|gist|api|secret)\b", "acts on GitHub"),
    # Only a command that reads, copies, prints or sends a secrets file. Code or a script that merely names `.env`
    # (a config path in a Python edit, say) is code, not a secret being read, so it is not asked about.
    (r"\b(cat|type|more|less|head|tail|gc|Get-Content|Select-String|grep|rg|cp|copy|mv|move|xcopy|robocopy|scp|curl|"
     r"base64|certutil)\b[^|;&\n]*(\.env\b|\.ssh\b|mcp-secrets|credentials|id_rsa|id_ed25519|setup-token|\.claude[/\\])"
     r"|\bprintenv\b|Get-ChildItem\s+Env:", "reads or moves a secrets file"),
))

GUARDED_PATH_PARTS: Final = (".git", ".ssh", "mcp-secrets", ".claude", "AppData")
GUARDED_NAMES: Final = re.compile(r"^\.env(\..*)?$|credentials|id_rsa|id_ed25519|\.pem$|\.key$", re.IGNORECASE)


def guard(tool: str, tool_input: Mapping[str, object], home: Path) -> str:
    """Why this action still needs the user on autopilot; "" when Jarvis may go ahead."""
    if tool in SHELL_TOOLS:
        command = str(tool_input.get("command", ""))
        for pattern, why in GUARDED_COMMANDS:
            if pattern.search(command):
                return why
        return ""
    if tool in FILE_TOOLS:
        raw = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
        if not raw:
            return "no file named"
        path = PurePath(raw.replace("\\", "/"))
        if ".." in path.parts:
            return "a path with .."
        if not _inside(raw, home):
            return "a file outside the home folder"
        lowered = {part.lower() for part in path.parts}
        if any(part.lower() in lowered for part in GUARDED_PATH_PARTS):
            return "a protected folder"
        if GUARDED_NAMES.search(path.name):
            return "a secrets file"
        return ""
    return "it acts outside this computer or is not a file edit or command"


def _inside(raw: str, home: Path) -> bool:
    """Is the path inside `home`? Compared as text, case-insensitively (Windows), with either slash."""
    def norm(text: str) -> str:
        return text.replace("\\", "/").rstrip("/").lower()
    path, root = norm(raw), norm(str(home))
    if len(path) > 1 and path[1] == ":" or path.startswith("/"):
        return path == root or path.startswith(root + "/")
    return True  # relative: Claude Code resolves it inside the working folder, which is in home


class Autopilot:
    """The on/off setting (data/autopilot.json) and the log of what it allowed (data/autopilot.jsonl)."""

    def __init__(self, data_dir: Path, home: Path | None = None, clock: Callable[[], float] = time.time) -> None:
        self.data_dir = data_dir
        self.home = home or Path.home()
        self._clock = clock
        self._lock = threading.Lock()

    @property
    def settings_path(self) -> Path:
        return self.data_dir / "autopilot.json"

    @property
    def log_path(self) -> Path:
        return self.data_dir / "autopilot.jsonl"

    def is_on(self) -> bool:
        try:
            return bool(json.loads(self.settings_path.read_text(encoding="utf-8")).get("on"))
        except (OSError, ValueError, AttributeError):
            return False

    def set_on(self, on: bool) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(json.dumps({"on": on}), encoding="utf-8")

    def allows(self, tool: str, tool_input: Mapping[str, object]) -> bool:
        return self.is_on() and not guard(tool, tool_input, self.home)

    def verdict(self, tool: str, tool_input: Mapping[str, object]) -> str | None:
        """None when autopilot is off; "" when the action may go ahead; else why it still needs the user."""
        return guard(tool, tool_input, self.home) if self.is_on() else None

    def record(self, tool: str, summary: str) -> None:
        line = json.dumps({"at": round(self._clock(), 1), "tool": tool, "summary": summary[:200]}, ensure_ascii=False)
        try:
            with self._lock, self.log_path.open("a", encoding="utf-8") as out:
                out.write(line + "\n")
        except OSError:
            pass  # the log is a convenience; the action was allowed either way

    def recent(self, limit: int = 30) -> list[dict[str, object]]:
        try:
            lines = self.log_path.read_text(encoding="utf-8").splitlines()[-limit:]
        except OSError:
            return []
        out: list[dict[str, object]] = []
        for line in lines:
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
        return out
