"""The run log, `data/runs.jsonl`: one line per run (model, seconds, tokens, counts; never the request text).

Each line carries an `id` and the `origin` computer that wrote it, so the two computers' logs join without
duplicates (N7, docs/sync.md). The file is append-only and every line has a single writer, so a computer sends
the other only the lines it wrote itself: nothing is ever sent back. The sync cursor is the number of this
computer's own lines already sent. Lines written before ids existed stay local.
"""

from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path


class RunLog:
    def __init__(self, path: Path | None, origin: str) -> None:
        self.path = path
        self.origin = origin
        self._lock = threading.Lock()

    def append(self, entry: Mapping[str, object]) -> None:
        if self.path is None:
            return
        line = {**entry, "id": uuid.uuid4().hex, "origin": self.origin}
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as log:
                    log.write(json.dumps(line) + "\n")
            except OSError:
                pass

    def _entries(self) -> list[dict[str, object]]:
        if self.path is None or not self.path.exists():
            return []
        entries = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
        return entries

    def own_since(self, cursor: int, limit: int = 1000) -> tuple[list[dict[str, object]], int]:
        """This computer's own lines after the first `cursor` of them, and the new cursor."""
        with self._lock:
            own = [e for e in self._entries() if e.get("origin") == self.origin and isinstance(e.get("id"), str)]
        page = own[cursor:cursor + limit]
        return page, cursor + len(page)

    def merge(self, entries: Iterable[Mapping[str, object]]) -> int:
        """Append the other computer's lines this log lacks; returns how many were added."""
        if self.path is None:
            return 0
        with self._lock:
            known = {e.get("id") for e in self._entries()}
            new = [dict(e) for e in entries
                   if isinstance(e.get("id"), str) and e.get("id") not in known and e.get("origin") != self.origin]
            if new:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as log:
                    log.writelines(json.dumps(e) + "\n" for e in new)
        return len(new)
