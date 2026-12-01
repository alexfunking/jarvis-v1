"""A working folder per chat, and trusted mode (daily-driver step 4).

`/folder C:\\Users\\me\\Desktop\\Assignments\\Course` gives the current chat a folder: Jarvis can read everything in it
(`--add-dir`) and works there, while his own place stays the vault (Claude Code keys its sessions by the folder
it starts in, so the session never moves). Changes in the folder still wait for an approval, each one, unless
the user says `/trust`: then edits inside that folder and the usual build and run commands (SAFE_COMMANDS) go
ahead without asking. Anything outside the folder, and any other command, still asks. `/untrust` and
`/folder off` undo it.

These are decisions about this computer, so they are kept here (`data/workspaces.json`) and never synced. A
folder must exist, sit inside the user's home folder, and not be one of the places that hold secrets.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Final

# Commands a trusted folder runs without asking (Claude Code's `Bash(<prefix>:*)` rules). They run code, so trust
# is the user's explicit choice per chat.
SAFE_COMMANDS: Final = (
    "python", "py", "uv run", "uv sync", "uv add", "pytest", "pip install", "pip list",
    "xelatex", "pdflatex", "latexmk", "bibtex", "biber",
    "jupyter nbconvert", "jupyter execute",
    "git status", "git diff", "git log", "git add", "git commit",
    "node", "npm run", "npm test", "npx tsc",
    "ls", "dir", "cat", "type", "head", "tail", "wc", "mkdir", "cd",
)
BLOCKED_PARTS: Final = (".ssh", ".gnupg", "appdata", ".claude", ".aws", ".azure", ".kube", ".config")


@dataclass(frozen=True, slots=True)
class Workspace:
    folder: Path
    trusted: bool = False

    def describe(self) -> str:
        return f"📁 {self.folder}" + (" · trusted" if self.trusted else " · changes ask first")


def check_folder(text: str, home: Path | None = None) -> Path | str:
    """The folder to use, or what is wrong with it."""
    home = (home or Path.home()).resolve()
    raw = text.strip().strip('"').strip("'")
    if not raw:
        return "give a folder, like /folder C:\\Users\\you\\Desktop\\Assignments\\Course"
    try:
        folder = Path(raw).expanduser().resolve()
    except (OSError, RuntimeError):
        return "that is not a folder path"
    if not folder.is_dir():
        return f"there is no folder {folder}"
    if folder == home or home not in folder.parents:
        return "the folder must be inside your home folder (and not the home folder itself)"
    lowered = [part.lower() for part in folder.relative_to(home).parts]
    if any(part in BLOCKED_PARTS for part in lowered):
        return "that folder holds settings or secrets; pick the project's own folder"
    return folder


def instructions(workspace: Workspace, changes: bool) -> str:
    where = (f"Working folder for this chat: {workspace.folder}. Work there: read its files, create and change "
             "files in it, and run commands from it (use absolute paths, or cd into it first). To look around or "
             "read, use Glob, Grep and Read, never a shell command: they need no approval, while a command does. "
             "Your own notes stay in the vault as usual.")
    if not changes:
        return where + " Changes are off on this computer, so only read it."
    if workspace.trusted:
        return where + (" The user trusts this folder: edits inside it and the usual build, run and test commands "
                        "go ahead without asking. Anything outside it, or any other command, still asks.")
    return where + " Each change in it waits for the user's approval."


def bash_rules() -> list[str]:
    return [f"Bash({command}:*)" for command in SAFE_COMMANDS]


class Workspaces:
    """conversation id -> Workspace, in one JSON file."""

    def __init__(self, path: Path | None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._items: dict[str, Workspace] = {}
        if path is not None and path.exists():
            try:
                for cid, value in json.loads(path.read_text(encoding="utf-8")).items():
                    self._items[str(cid)] = Workspace(Path(value["folder"]), bool(value.get("trusted")))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self._items = {}

    def _save(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({cid: {"folder": str(w.folder), "trusted": w.trusted}
                                   for cid, w in self._items.items()}, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self._path)

    def get(self, conversation_id: str) -> Workspace | None:
        with self._lock:
            found = self._items.get(conversation_id)
        return found if found is not None and found.folder.is_dir() else None

    def set(self, conversation_id: str, workspace: Workspace | None) -> None:
        with self._lock:
            if workspace is None:
                self._items.pop(conversation_id, None)
            else:
                self._items[conversation_id] = workspace
            self._save()

    def command(self, conversation_id: str, text: str, home: Path | None = None) -> str | None:
        """Run `/folder …`, `/trust` or `/untrust` for a chat; the reply, or None when `text` is not one."""
        word, _, rest = text.strip().partition(" ")
        word = word.lower()
        current = self.get(conversation_id)
        if word == "/folder":
            if not rest.strip():
                return current.describe() if current else "No folder for this chat. /folder <path> sets one."
            if rest.strip().lower() in ("off", "none", "clear"):
                self.set(conversation_id, None)
                return "This chat has no working folder now."
            folder = check_folder(rest, home)
            if isinstance(folder, str):
                return f"Not set: {folder}."
            self.set(conversation_id, Workspace(folder))
            return (f"{Workspace(folder).describe()}. I'll work there; each change asks first. "
                    "/trust lets edits inside it and build or run commands go ahead without asking.")
        if word == "/trust":
            if current is None:
                return "Set a folder first: /folder <path>."
            self.set(conversation_id, Workspace(current.folder, True))
            return (f"Trusted: {current.folder}. Edits inside it and build, run and test commands (python, uv, "
                    "pytest, xelatex, jupyter, git commit…) go ahead without asking; they can run any code, so "
                    "use this for your own projects. Anything outside the folder still asks. /untrust undoes it.")
        if word == "/untrust":
            if current is None or not current.trusted:
                return "This chat's folder is not trusted."
            self.set(conversation_id, Workspace(current.folder, False))
            return f"Not trusted any more: {current.folder}. Each change asks first again."
        return None


WORKSPACE_COMMANDS: Final = ("/folder", "/trust", "/untrust")


def is_command(text: str) -> bool:
    return text.strip().split(" ", 1)[0].lower() in WORKSPACE_COMMANDS
