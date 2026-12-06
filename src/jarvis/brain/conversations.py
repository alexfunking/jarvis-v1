"""Conversations with Jarvis: each one is its own Claude Code session, continued with `--resume`.

`claude_turns` counts the turns that session has seen. Turns it missed (answered by the local model or Gemini,
imported from the backup Brain, or synced from the other computer, whose sessions stay there) are handed to
Claude with the next request, so the conversation reads the same whichever model answered. Each turn's
`reviewed` says whether it was reviewed for memory (see `tasks.TaskQueue.review_idle`).

Sync (N7, docs/sync.md): every conversation and every turn has a unique id and the `origin` computer that made
it, a delete is a tombstone (`deleted_at`), and `merge` joins two copies of a conversation by fixed rules, so the
desktop and the laptop converge without a human. `session_id` and `claude_turns` belong to this computer's Claude
Code and are never synced. `changed` is this computer's clock at the last change, the cursor for "what changed
since". Only the origin computer reviews a chat for memory, so no chat is reviewed twice.

The turns are kept in one JSON file, so the interface can list the conversations and show their history
after a restart. With `transcripts` set, every chat is also written there as a Markdown file that Jarvis
can search when the user refers to an earlier conversation. Both hold what the user asked, so they live
under the ignored `data/` folder and never in git.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Final

TITLE_CHARS: Final = 60
DEFAULT_ORIGIN: Final = "desktop"


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True, slots=True)
class Turn:
    role: str  # "user" or "jarvis"
    text: str
    at: float
    model: str = ""
    seconds: float | None = None
    ok: bool = True
    team: str = ""  # the subagents that worked on this answer, e.g. "scout×2, expert"
    artifacts: tuple[str, ...] = ()  # the artifacts this answer created or changed (artifacts.py)
    turn_id: str = ""  # unique across both computers; made when empty
    origin: str = ""  # the computer that wrote it; set by the store when empty
    reviewed: bool = False  # reviewed for memory; true wins in a merge

    def __post_init__(self) -> None:
        object.__setattr__(self, "artifacts", tuple(self.artifacts))  # saved as a JSON list
        if not self.turn_id:
            object.__setattr__(self, "turn_id", new_id())


@dataclass(frozen=True, slots=True)
class Conversation:
    id: str
    title: str
    created: float
    updated: float
    session_id: str = ""  # this computer's Claude Code session; never synced
    turns: tuple[Turn, ...] = field(default_factory=tuple)
    claude_turns: int = 0  # how many of `turns` this computer's Claude session has seen; never synced
    origin: str = ""
    deleted_at: float | None = None  # a tombstone: the chat was deleted on one of the computers
    changed: float = 0.0  # this computer's clock at the last change (the sync cursor); never synced
    category: str = ""  # set by Jarvis (TaskQueue.categorize_idle) or the user; synced, the later one wins
    category_at: float = 0.0

    @property
    def reviewed_turns(self) -> int:
        """How many turns from the start are reviewed for memory."""
        count = 0
        for turn in self.turns:
            if not turn.reviewed:
                break
            count += 1
        return count

    def unseen_by_claude(self) -> tuple[Turn, ...]:
        """The turns the Claude session has not seen; all of them when there is no session yet."""
        return self.turns[self.claude_turns:] if self.session_id else self.turns

    def summary(self) -> dict[str, object]:
        return {"id": self.id, "title": self.title, "updated": self.updated, "turns": len(self.turns),
                "category": self.category}

    def to_json(self) -> dict[str, object]:
        return {**self.summary(), "messages": [asdict(turn) for turn in self.turns]}

    def to_sync(self) -> dict[str, object]:
        """What the other computer gets: everything but this computer's session and cursor."""
        return {"id": self.id, "title": self.title, "created": self.created, "updated": self.updated,
                "origin": self.origin, "deleted_at": self.deleted_at, "turns": [asdict(t) for t in self.turns],
                "category": self.category, "category_at": self.category_at}

    def transcript_name(self) -> str:
        return f"{time.strftime('%Y-%m-%d', time.localtime(self.created))} {self.id}.md"

    def to_markdown(self) -> str:
        day = time.strftime("%Y-%m-%d %H:%M", time.localtime(self.created))
        lines = [f"# {self.title}", "", f"Started {day}, chat id {self.id}.", ""]
        for turn in self.turns:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(turn.at))
            who = "User" if turn.role == "user" else f"Jarvis ({turn.model})" if turn.model else "Jarvis"
            failed = " (failed)" if not turn.ok else ""
            lines += [f"## {who}, {when}{failed}", "", turn.text, ""]
        return "\n".join(lines)


MAX_CATEGORY = 40


def title_for(prompt: str) -> str:
    line = " ".join(prompt.split())
    return line if len(line) <= TITLE_CHARS else line[: TITLE_CHARS - 1].rstrip() + "…"


def turn_from(data: Mapping[str, object]) -> Turn:
    known = {k: v for k, v in data.items() if k in Turn.__dataclass_fields__}
    return Turn(**known)  # type: ignore[arg-type]


def merge(local: Conversation | None, remote: Mapping[str, object]) -> Conversation:
    """One conversation from this computer's copy and the other computer's (`to_sync` form).

    Turns: a union by `turn_id`, sorted by time; `reviewed` true wins. Title: from the copy updated last.
    A tombstone wins over everything and drops the turns. This computer's session and count are kept."""
    raw_turns = remote.get("turns")
    remote_turns = [turn_from(t) for t in raw_turns if isinstance(t, Mapping)] if isinstance(raw_turns, list) else []
    remote_deleted = remote.get("deleted_at")
    remote_updated = float(remote.get("updated", 0.0))  # type: ignore[arg-type]
    if local is None:
        local = Conversation(str(remote["id"]), str(remote.get("title", "")), float(remote.get("created", 0.0)),  # type: ignore[arg-type]
                             remote_updated, origin=str(remote.get("origin", "")))
    deleted = [d for d in (local.deleted_at, remote_deleted) if isinstance(d, (int, float))]
    if deleted:
        return replace(local, title="", turns=(), deleted_at=float(max(deleted)), session_id="", claude_turns=0,
                       updated=max(local.updated, remote_updated))
    turns: dict[str, Turn] = {t.turn_id: t for t in local.turns}
    for theirs in remote_turns:
        mine = turns.get(theirs.turn_id)
        turns[theirs.turn_id] = theirs if mine is None else replace(mine, reviewed=mine.reviewed or theirs.reviewed)
    newer_title = str(remote.get("title", "")) if remote_updated > local.updated else local.title
    remote_category_at = remote.get("category_at")
    if isinstance(remote_category_at, (int, float)) and remote_category_at > local.category_at:
        local = replace(local, category=str(remote.get("category", ""))[:MAX_CATEGORY], category_at=float(remote_category_at))
    return replace(local, title=newer_title or local.title, updated=max(local.updated, remote_updated),
                   turns=tuple(sorted(turns.values(), key=lambda t: (t.at, t.turn_id))),
                   origin=local.origin or str(remote.get("origin", "")))


def same_content(a: Conversation, b: Conversation) -> bool:
    """True when a merge changed nothing worth syncing (so a synced copy is not sent back and forth)."""
    return a.to_sync() == b.to_sync()


class ConversationStore:
    """All conversations in memory, written to `path` after every change (None keeps them in memory only).
    `origin` names this computer on every record it makes."""

    def __init__(self, path: Path | None = None, transcripts: Path | None = None,
                 origin: str = DEFAULT_ORIGIN, review_all: bool = False) -> None:
        self._path = path
        self.transcripts = transcripts
        self.origin = origin
        # Each computer reviews only its own chats (`origin`), so no chat is reviewed twice. `review_all` is for a
        # computer whose peer is a read-only backup that never reviews; the Brain no longer sets it (1.12.2026,
        # when the laptop became a full copy).
        self.review_all = review_all
        self._lock = threading.Lock()
        self._clock_last = 0.0
        self._migrated = False
        self._items: dict[str, Conversation] = self._load()
        if self._migrated:
            self._save()  # ids made for old records must stay the same after the next start
        if transcripts is not None:
            for conversation in self._items.values():
                if conversation.deleted_at is None and not (transcripts / conversation.transcript_name()).exists():
                    self._write_transcript(conversation)

    def _now(self) -> float:
        """This computer's clock for `changed`, strictly increasing so no change shares a cursor value."""
        self._clock_last = max(time.time(), self._clock_last + 1e-6)
        return self._clock_last

    def _load(self) -> dict[str, Conversation]:
        if self._path is None or not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        items: dict[str, Conversation] = {}
        for entry in raw if isinstance(raw, list) else []:
            try:
                if "reviewed_turns" in entry or "origin" not in entry or any(
                        not isinstance(t, dict) or "turn_id" not in t for t in entry.get("turns", [])):
                    self._migrated = True
                reviewed_count = int(entry.pop("reviewed_turns", 0))  # saved before turns had `reviewed`
                origin = entry.get("origin") or DEFAULT_ORIGIN  # everything before sync was the desktop's
                turns = tuple(
                    replace(turn_from(t), origin=t.get("origin") or origin,
                            reviewed=bool(t.get("reviewed")) or i < reviewed_count)
                    for i, t in enumerate(entry.pop("turns", [])))
                if "claude_turns" not in entry and entry.get("session_id"):
                    entry["claude_turns"] = len(turns)  # saved before the count existed: its session saw them all
                entry["origin"] = origin
                entry.setdefault("changed", entry.get("updated", 0.0))
                conversation = Conversation(**entry, turns=turns)
            except (TypeError, ValueError, AttributeError):
                continue
            items[conversation.id] = conversation
            self._clock_last = max(self._clock_last, conversation.changed)
        return items

    def _save(self, changed: Conversation | None = None) -> None:
        if changed is not None:
            self._write_transcript(changed)
        if self._path is None:
            return
        data = [asdict(conversation) for conversation in self._items.values()]
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._path)

    def _write_transcript(self, conversation: Conversation) -> None:
        if self.transcripts is None:
            return
        target = self.transcripts / conversation.transcript_name()
        try:
            if conversation.deleted_at is not None:
                target.unlink(missing_ok=True)
                return
            if not conversation.turns:
                return
            self.transcripts.mkdir(parents=True, exist_ok=True)
            target.write_text(conversation.to_markdown(), encoding="utf-8")
        except OSError:
            pass

    def _own(self, turn: Turn) -> Turn:
        return turn if turn.origin else replace(turn, origin=self.origin)

    def create(self, first_prompt: str = "") -> Conversation:
        now = time.time()
        with self._lock:
            conversation = Conversation(new_id()[:12], title_for(first_prompt) or "New chat", now, now,
                                        origin=self.origin, changed=self._now())
            self._items[conversation.id] = conversation
            self._save()
        return conversation

    def get(self, conversation_id: str) -> Conversation | None:
        with self._lock:
            found = self._items.get(conversation_id)
        return None if found is None or found.deleted_at is not None else found

    def recent(self, limit: int = 30) -> list[Conversation]:
        with self._lock:
            items = sorted((c for c in self._items.values() if c.deleted_at is None),
                           key=lambda c: c.updated, reverse=True)
        return items[:limit]

    def add_exchange(
        self, conversation_id: str, question: Turn, answer: Turn, session_id: str, claude_saw_all: bool = False,
    ) -> None:
        """Append a question and its answer; `claude_saw_all` marks every turn, these two too, as seen."""
        with self._lock:
            conversation = self._items.get(conversation_id)
            if conversation is None or conversation.deleted_at is not None:
                return
            title = conversation.title
            if not conversation.turns and title == "New chat":
                title = title_for(question.text)
            turns = (*conversation.turns, self._own(question), self._own(answer))
            updated = replace(
                conversation, title=title, updated=answer.at, session_id=session_id or conversation.session_id,
                turns=turns, claude_turns=len(turns) if claude_saw_all else conversation.claude_turns,
                changed=self._now(),
            )
            self._items[conversation_id] = updated
            self._save(updated)

    def add_imported(self, title: str, created: float, turns: tuple[Turn, ...]) -> Conversation:
        """A conversation held elsewhere (the backup Brain, the daily brief), with no Claude session here."""
        updated = max((turn.at for turn in turns), default=created)
        with self._lock:
            conversation = Conversation(new_id()[:12], title_for(title) or "Imported chat", created, updated,
                                        turns=tuple(self._own(t) for t in turns), origin=self.origin,
                                        changed=self._now())
            self._items[conversation.id] = conversation
            self._save(conversation)
        return conversation

    def unreviewed(self, idle_since: float) -> list[Conversation]:
        """This computer's chats with turns not yet reviewed for memory and no new turn after `idle_since`,
        oldest first. Chats from the other computer are reviewed there."""
        with self._lock:
            items = [c for c in self._items.values()
                     if c.deleted_at is None and (self.review_all or c.origin == self.origin)
                     and c.updated <= idle_since
                     and any(not t.reviewed for t in c.turns)]
        return sorted(items, key=lambda c: c.updated)

    def mark_reviewed(self, conversation_id: str, turns: int) -> None:
        """Mark the first `turns` turns reviewed (the count the review saw)."""
        with self._lock:
            conversation = self._items.get(conversation_id)
            if conversation is None:
                return
            marked = tuple(replace(t, reviewed=True) if i < turns else t for i, t in enumerate(conversation.turns))
            if marked == conversation.turns:
                return
            self._items[conversation_id] = replace(conversation, turns=marked, changed=self._now())
            self._save()

    def set_category(self, conversation_id: str, category: str, at: float | None = None) -> bool:
        """File a chat under a category (an empty one takes it out); False for an unknown or deleted chat."""
        clean = " ".join(category.split())[:MAX_CATEGORY]
        with self._lock:
            found = self._items.get(conversation_id)
            if found is None or found.deleted_at is not None:
                return False
            if found.category == clean:
                return True
            updated = replace(found, category=clean, category_at=at if at is not None else time.time(),
                              changed=self._now())
            self._items[conversation_id] = updated
            self._save()
            return True

    def uncategorized(self, idle_since: float, limit: int = 20) -> list[Conversation]:
        """This computer's chats with turns but no category, quiet since `idle_since`, oldest first."""
        with self._lock:
            items = [c for c in self._items.values()
                     if c.deleted_at is None and not c.category and c.turns and c.origin == self.origin
                     and c.updated <= idle_since]
        return sorted(items, key=lambda c: c.updated)[:limit]

    def categories(self) -> list[str]:
        """The categories in use, most chats first."""
        with self._lock:
            names = [c.category for c in self._items.values() if c.deleted_at is None and c.category]
        return sorted(set(names), key=lambda n: (-names.count(n), n))

    def delete(self, conversation_id: str) -> bool:
        """A tombstone, so the other computer deletes its copy too instead of bringing it back."""
        with self._lock:
            found = self._items.get(conversation_id)
            if found is None or found.deleted_at is not None:
                return False
            now = time.time()
            tombstone = replace(found, title="", turns=(), session_id="", claude_turns=0, deleted_at=now,
                                updated=max(found.updated, now), changed=self._now())
            self._items[conversation_id] = tombstone
            self._save()
            if self.transcripts is not None:
                (self.transcripts / found.transcript_name()).unlink(missing_ok=True)
            return True

    # ---- sync (sync.py) ------------------------------------------------------------------------------------
    def changes_since(self, cursor: float) -> tuple[list[dict[str, object]], float]:
        """Every conversation changed on this computer after `cursor` (this computer's clock), and the new cursor."""
        with self._lock:
            changed = [c for c in self._items.values() if c.changed > cursor]
            new_cursor = max([cursor, *(c.changed for c in changed)])
        return [c.to_sync() for c in sorted(changed, key=lambda c: c.changed)], new_cursor

    def apply_remote(self, records: Iterable[Mapping[str, object]]) -> int:
        """Merge the other computer's conversations; returns how many changed here."""
        count = 0
        with self._lock:
            for record in records:
                if not isinstance(record.get("id"), str):
                    continue
                local = self._items.get(str(record["id"]))
                merged = merge(local, record)
                if local is not None and same_content(local, merged):
                    continue
                merged = replace(merged, changed=self._now())
                self._items[merged.id] = merged
                self._write_transcript(merged)
                count += 1
            if count:
                self._save()
        return count
