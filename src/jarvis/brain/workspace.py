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

# The beta (`/beta`): a test copy of Jarvis next to this checkout, made and run by scripts/beta.ps1 from THIS
# checkout (never the beta's own copy of the script, which Jarvis may edit there).
BETA_SCRIPT: Final = Path(__file__).resolve().parents[3] / "scripts" / "beta.ps1"
BETA_PORT: Final = 8701


def beta_command() -> str:
    """The one command a beta chat runs without asking, followed by -Action reset|start|stop|status."""
    return f"powershell.exe -NoProfile -ExecutionPolicy Bypass -File {BETA_SCRIPT.as_posix()}"


@dataclass(frozen=True, slots=True)
class Workspace:
    folder: Path
    trusted: bool = False
    beta: bool = False  # the beta copy: trusted, and its script runs without asking

    def describe(self) -> str:
        if self.beta:
            return f"🧪 beta {self.folder} · runs without asking · http://127.0.0.1:{BETA_PORT}"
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
    if workspace.beta:
        run = beta_command()
        return where + (
            " This is the BETA: a test copy of Jarvis, separate from the real one the user runs. Make every change "
            "here and never in the real checkout; edits here, the usual build, run and test commands, and the beta "
            f"script go ahead without asking. The script: `{run} -Action reset` makes the copy afresh from the real "
            "checkout including its uncommitted work (it erases earlier beta changes), `-Action start` (re)starts "
            f"the beta Brain on http://127.0.0.1:{BETA_PORT} and opens it for the user, `-Action stop`, "
            "`-Action status`. The beta Brain reaches nobody (no Telegram, brief, sync, routines) and cannot write "
            "the vault. Do the user's whole request: change, run the tests (`uv run pytest` from the beta folder), "
            "start the beta, then say what to look at there. Nothing is committed or copied back to the real "
            "checkout unless the user asks; anything outside this folder, and any other command, still asks.")
    if workspace.trusted:
        return where + (" The user trusts this folder: edits inside it and the usual build, run and test commands "
                        "go ahead without asking. Anything outside it, or any other command, still asks.")
    return where + " Each change in it waits for the user's approval."


def bash_rules(beta: bool = False) -> list[str]:
    return [f"Bash({command}:*)" for command in SAFE_COMMANDS] + ([f"Bash({beta_command()}:*)"] if beta else [])


class Workspaces:
    """conversation id -> Workspace, in one JSON file. `beta_dir` is where `/beta` works (None: no /beta here)."""

    def __init__(self, path: Path | None, beta_dir: Path | None = None) -> None:
        self._path = path
        self._beta_dir = beta_dir
        self._lock = threading.Lock()
        self._items: dict[str, Workspace] = {}
        if path is not None and path.exists():
            try:
                for cid, value in json.loads(path.read_text(encoding="utf-8")).items():
                    self._items[str(cid)] = Workspace(Path(value["folder"]), bool(value.get("trusted")),
                                                      bool(value.get("beta")))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self._items = {}

    def _save(self) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps({cid: {"folder": str(w.folder), "trusted": w.trusted, "beta": w.beta}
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
        if word == "/beta":
            if self._beta_dir is None:
                return "There is no beta here (this is the beta itself, or the backup)."
            if rest.strip().lower() in ("off", "stop", "none"):
                self.set(conversation_id, None)
                return ("This chat is out of the beta. The beta copy and its Brain stay as they are; "
                        "ask me to stop it if you want.")
            self._beta_dir.mkdir(parents=True, exist_ok=True)  # the script fills it on the first reset
            beta = Workspace(self._beta_dir.resolve(), trusted=True, beta=True)
            self.set(conversation_id, beta)
            return (f"{beta.describe()}. In this chat I work on a test copy of Jarvis: I change it, run its tests "
                    f"and start it on port {BETA_PORT} without asking you each step, then tell you what to check. "
                    "Your real Jarvis is not touched. Commands other than build, test and the beta script still ask. "
                    "/beta off ends it.")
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


WORKSPACE_COMMANDS: Final = ("/folder", "/trust", "/untrust", "/beta")


def is_command(text: str) -> bool:
    return text.strip().split(" ", 1)[0].lower() in WORKSPACE_COMMANDS
