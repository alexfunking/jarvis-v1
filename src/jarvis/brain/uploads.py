"""Files the user gives Jarvis: a PDF, a photo of a page, a screenshot, a notebook (daily-driver step 3).

From the HUD (pick, drag or paste) or Telegram (a photo or a document), a file is saved in `data/uploads` under a
safe name and the request says where it is; Claude Code reads it with Read, which handles text, PDFs and images.
The folder is added to every run (`--add-dir`) and files older than KEEP_DAYS are removed at start.
"""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Final

MAX_BYTES: Final = 20_000_000  # also Telegram's limit for a bot downloading a file
KEEP_DAYS: Final = 30
NAME_RE: Final = re.compile(r"[^A-Za-z0-9._\-א-ת ]+")
ID_RE: Final = re.compile(r"^[0-9a-f]{10}-[^/\\]{1,120}$")


def safe_name(name: str) -> str:
    """A file name with no path and no odd characters; Hebrew letters stay."""
    base = Path(name.replace("\\", "/")).name.strip() or "file"
    cleaned = NAME_RE.sub("_", base).strip(". ") or "file"
    return cleaned[-100:]


def save(folder: Path, name: str, data: bytes) -> Path:
    if not data:
        raise ValueError("the file is empty")
    if len(data) > MAX_BYTES:
        raise ValueError(f"the file is larger than {MAX_BYTES // 1_000_000} MB")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{uuid.uuid4().hex[:10]}-{safe_name(name)}"
    path.write_bytes(data)
    return path


def resolve(folder: Path, upload_id: str) -> Path | None:
    """The saved file for an id the HUD got back from an upload; None for anything else."""
    if not ID_RE.match(upload_id):
        return None
    path = folder / upload_id
    return path if path.is_file() and path.parent == folder else None


def attach_note(paths: Sequence[Path]) -> str:
    """The line added to a request that comes with files."""
    if not paths:
        return ""
    listed = "\n".join(f"- {p}" for p in paths)
    return f"\n\nFiles the user attached to this message (read each with the Read tool before answering):\n{listed}"


def clean(folder: Path, now: float | None = None) -> int:
    """Remove uploads older than KEEP_DAYS; returns how many."""
    if not folder.is_dir():
        return 0
    limit = (now if now is not None else time.time()) - KEEP_DAYS * 86400
    removed = 0
    for path in folder.iterdir():
        if path.is_file() and path.stat().st_mtime < limit:
            path.unlink(missing_ok=True)
            removed += 1
    return removed
