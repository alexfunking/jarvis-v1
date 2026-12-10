"""Approvals: every change Jarvis wants to make waits for the user to approve it in the interface.

On the desktop, Ask Jarvis runs `claude -p` with the tools that change things (Edit, Write, Bash) and
`--permission-prompt-tool mcp__jarvis__approve`. Claude Code allows reads and read-only commands on its
own and writes to the memory folder through an allow rule; anything else is a permission prompt, which it
sends to that MCP tool (`approve_mcp.py`, started by Claude Code from `data/mcp.json`). The tool posts the
request to the Brain (`POST /api/approvals/ask`, with a secret made at each start, not the user's token),
and the Brain holds it here until the user answers in the HUD or it expires.

A rejection or an expiry is a deny, and Claude Code then does not make the change. Only autopilot
(autopilot.py), which the user turns on, approves without asking, and never what its guard names.

Questions: with `ask_user` Jarvis asks the user a strategy question (which approach, how far to go) with a few
options, instead of asking them to approve code. It waits here like an approval, as kind "question", and the
answer goes back to him as text; no answer in time means he goes with his own recommendation.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from jarvis.brain.autopilot import Autopilot

SERVER_NAME: Final = "jarvis"  # the MCP server in data/mcp.json
TOOL_NAME: Final = "approve"
PROMPT_TOOL: Final = f"mcp__{SERVER_NAME}__{TOOL_NAME}"  # what --permission-prompt-tool names
PROPOSE_TOOL_NAME: Final = "propose_mcp"  # asks the user to enable one of Jarvis's MCP servers (mcps.py)
PROPOSE_TOOL: Final = f"mcp__{SERVER_NAME}__{PROPOSE_TOOL_NAME}"
# Routines (routines.py): Jarvis sets, lists and cancels them without an approval; what they do later still asks.
SCHEDULE_TOOL_NAME: Final = "schedule"
LIST_ROUTINES_TOOL_NAME: Final = "list_routines"
CANCEL_ROUTINE_TOOL_NAME: Final = "cancel_routine"
ROUTINE_TOOLS: Final = tuple(f"mcp__{SERVER_NAME}__{name}" for name in (
    SCHEDULE_TOOL_NAME, LIST_ROUTINES_TOOL_NAME, CANCEL_ROUTINE_TOOL_NAME))
# Files (documents.py): Word, Excel, PowerPoint or PDF from an artifact, made by the Brain; no approval.
MAKE_FILE_TOOL_NAME: Final = "make_file"
MAKE_FILE_TOOL: Final = f"mcp__{SERVER_NAME}__{MAKE_FILE_TOOL_NAME}"
# Strategy questions to the user (ask_user): allowed without an approval, answered in the HUD or on Telegram.
QUESTION_TOOL_NAME: Final = "ask_user"
QUESTION_TOOL: Final = f"mcp__{SERVER_NAME}__{QUESTION_TOOL_NAME}"
# Filing a token the user pasted (secret_intake.py): the Brain holds the value, the tool names slot, target and key.
SECRET_TOOL_NAME: Final = "place_secret"
SECRET_TOOL: Final = f"mcp__{SERVER_NAME}__{SECRET_TOOL_NAME}"
QUESTION_TIMEOUT_SECONDS: Final = 10 * 60
MAX_OPTIONS: Final = 4
# The browser's reading tools (browser.py): allowed without an approval, like WebFetch.
BROWSER_OPEN_TOOL_NAME: Final = "browser_open"
BROWSER_READ_TOOL_NAME: Final = "browser_read"
BROWSER_SCREENSHOT_TOOL_NAME: Final = "browser_screenshot"
BROWSER_READ_TOOLS: Final = tuple(f"mcp__{SERVER_NAME}__{name}" for name in (
    BROWSER_OPEN_TOOL_NAME, BROWSER_READ_TOOL_NAME, BROWSER_SCREENSHOT_TOOL_NAME))
# Its actions: allowed for Claude Code, because the Brain asks the user itself with a summary from the page.
BROWSER_ACTION_TOOL_NAMES: Final = ("browser_click", "browser_type", "browser_choose", "browser_press")
BROWSER_ACTION_TOOLS: Final = tuple(f"mcp__{SERVER_NAME}__{name}" for name in BROWSER_ACTION_TOOL_NAMES)
APPROVAL_TIMEOUT_SECONDS: Final = 5 * 60
MAX_DETAIL_CHARS: Final = 4000
KEEP: Final = 30

PENDING: Final = "pending"
APPROVED: Final = "approved"
REJECTED: Final = "rejected"
EXPIRED: Final = "expired"
CHANGE: Final = "change"
QUESTION: Final = "question"


@dataclass(frozen=True, slots=True)
class Approval:
    id: str
    tool: str
    summary: str  # one line: "Write C:\Vault\note.md", "Run a command"
    detail: str  # what will change: the command, the new text, or the replaced and new text
    created: float
    expires: float
    state: str = PENDING
    kind: str = CHANGE  # or QUESTION: `summary` is the question, `options` the choices, `answer` the reply
    options: tuple[str, ...] = ()
    answer: str = ""

    def to_json(self) -> dict[str, object]:
        return asdict(self)


def _clip(text: str, limit: int = MAX_DETAIL_CHARS) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe(tool: str, tool_input: Mapping[str, object]) -> tuple[str, str]:
    """A summary line and the detail the user approves, from a Claude Code tool call."""
    path = str(tool_input.get("file_path") or tool_input.get("notebook_path") or "")
    if tool == "Bash" or tool == "PowerShell":
        command = str(tool_input.get("command", ""))
        why = str(tool_input.get("description", "")).strip()
        return (f"Run a command: {why}" if why else "Run a command"), _clip(command)
    if tool == "Write":
        return f"Write {path}", _clip(str(tool_input.get("content", "")))
    if tool == "Edit":
        old = str(tool_input.get("old_string", ""))
        new = str(tool_input.get("new_string", ""))
        every = " (every occurrence)" if tool_input.get("replace_all") else ""
        half = MAX_DETAIL_CHARS // 2
        return f"Edit {path}{every}", f"Replace:\n{_clip(old, half)}\n\nWith:\n{_clip(new, half)}"
    if tool == "NotebookEdit":
        return f"Edit notebook {path}", _clip(str(tool_input.get("new_source", "")))
    return f"Use {tool}", _clip(json.dumps(dict(tool_input), ensure_ascii=False, indent=2))


def allow(tool_input: Mapping[str, object]) -> dict[str, object]:
    """The permission prompt answer that lets Claude Code go ahead, unchanged."""
    return {"behavior": "allow", "updatedInput": dict(tool_input)}


def deny(message: str) -> dict[str, object]:
    return {"behavior": "deny", "message": message}


class ApprovalStore:
    """Pending and recent approvals. `ask` blocks its caller (a worker thread) until the user answers."""

    def __init__(self, clock: Callable[[], float] = time.time,
                 timeout: float = APPROVAL_TIMEOUT_SECONDS, autopilot: Autopilot | None = None) -> None:
        self._clock = clock
        self._timeout = timeout
        self.autopilot = autopilot
        self._listeners: list[Callable[[str], None]] = []
        self._items: OrderedDict[str, Approval] = OrderedDict()
        self._changed = threading.Condition()

    def subscribe(self, listener: Callable[[str], None]) -> None:
        """Be told ("opened" or "closed") whenever a request starts or stops waiting: the push to the phone."""
        self._listeners.append(listener)

    def _fire(self, event: str) -> None:
        for listener in list(self._listeners):  # each on its own thread: a slow listener never holds the store
            threading.Thread(target=listener, args=(event,), daemon=True).start()

    def open(self, tool: str, tool_input: Mapping[str, object]) -> Approval:
        return self.open_custom(tool, *describe(tool, tool_input))

    def open_custom(self, tool: str, summary: str, detail: str, kind: str = CHANGE,
                    options: tuple[str, ...] = (), timeout: float | None = None) -> Approval:
        """An approval the Brain asks for itself (enabling an MCP server), with its own summary and detail."""
        now = self._clock()
        limit = 400 if kind == QUESTION else 200
        approval = Approval(uuid.uuid4().hex[:12], tool, summary[:limit], _clip(detail), now,
                            now + (self._timeout if timeout is None else timeout), kind=kind, options=options)
        with self._changed:
            self._items[approval.id] = approval
            while len(self._items) > KEEP:
                self._items.popitem(last=False)
            self._changed.notify_all()
        self._fire("opened")
        return approval

    def get(self, approval_id: str) -> Approval | None:
        with self._changed:
            return self._expire(approval_id)

    def pending(self) -> list[Approval]:
        with self._changed:
            items = [self._expire(key) for key in list(self._items)]
        return [item for item in items if item is not None and item.state == PENDING]

    def decide(self, approval_id: str, approve: bool, answer: str = "") -> Approval | None:
        """The user's answer; None for an unknown id. An answered or expired approval stays as it was. For a
        question, `answer` is the chosen option or the user's own words; approve=False means "your call"."""
        with self._changed:
            current = self._expire(approval_id)
            if current is None or current.state != PENDING:
                return current
            decided = replace(current, state=APPROVED if approve else REJECTED, answer=answer.strip()[:1000])
            self._items[approval_id] = decided
            self._changed.notify_all()
            self._fire("closed")
            return decided

    def wait(self, approval_id: str, poll: float = 1.0) -> str:
        """Block until the approval is answered or expires; returns its final state."""
        with self._changed:
            while True:
                current = self._expire(approval_id)
                if current is None:
                    return EXPIRED
                if current.state != PENDING:
                    return current.state
                self._changed.wait(timeout=min(poll, max(0.01, current.expires - self._clock())))

    def ask(self, tool: str, tool_input: Mapping[str, object]) -> dict[str, object]:
        """Open an approval, wait for the user, and answer the permission prompt. On autopilot, what its guard
        lets through is allowed at once and logged."""
        why = self.autopilot.verdict(tool, tool_input) if self.autopilot is not None else None
        if why == "" and self.autopilot is not None:
            self.autopilot.record(tool, describe(tool, tool_input)[0])
            return allow(tool_input)
        if why:
            return self._ask_plainly(tool, tool_input, why)
        approval = self.open(tool, tool_input)
        state = self.wait(approval.id)
        if state == APPROVED:
            return allow(tool_input)
        if state == REJECTED:
            return deny("The user rejected this change in the Jarvis interface. Do not try it another way; "
                        "say what you could not do and ask how to continue.")
        return deny("The user did not answer in time, so this change was not made. Say so in your answer.")

    def _ask_plainly(self, tool: str, tool_input: Mapping[str, object], why: str) -> dict[str, object]:
        """On autopilot a guarded action is asked as a plain question (what and why, no code or command shown),
        the way Claude Code asks about logistics and not about the code."""
        summary, _ = describe(tool, tool_input)
        asked = self.open_custom(tool, f"{summary}. Why I'm asking: {why}. Go ahead?", "", QUESTION,
                                 ("Yes, go ahead", "No, skip that"))
        state = self.wait(asked.id)
        answered = self.get(asked.id)
        if state == APPROVED and answered is not None and answered.answer.lower().startswith("yes"):
            if self.autopilot is not None:
                self.autopilot.record(tool, f"{summary} (you said yes)")
            return allow(tool_input)
        if state == EXPIRED:
            return deny("The user did not answer in time, so this was not done. Say so in your answer.")
        return deny("The user said no to this in the Jarvis interface. Do not try it another way; "
                    "say what you could not do and ask how to continue.")

    def question(self, question: str, options: list[str], context: str = "",
                 timeout: float = QUESTION_TIMEOUT_SECONDS) -> str:
        """Ask the user a strategy question and wait; the answer as text for Jarvis."""
        choices = tuple(o.strip()[:120] for o in options if o.strip())[:MAX_OPTIONS]
        asked = self.open_custom(QUESTION_TOOL, question.strip(), context.strip(), QUESTION, choices, timeout)
        state = self.wait(asked.id)
        answered = self.get(asked.id)
        answer = answered.answer if answered is not None else ""
        if state == APPROVED and answer:
            return f"The user answered: {answer}"
        if state == REJECTED:
            return "The user left this to you: go with your recommended option and say which one you took."
        return ("The user did not answer in time: go with your recommended option, say which one you took, "
                "and keep going.")

    def _expire(self, approval_id: str) -> Approval | None:
        """The approval, marked expired when its time is up. Call with the lock held."""
        current = self._items.get(approval_id)
        if current is not None and current.state == PENDING and self._clock() >= current.expires:
            current = replace(current, state=EXPIRED)
            self._items[approval_id] = current
            self._changed.notify_all()
            self._fire("closed")
        return current
