"""Artifacts: pages Jarvis makes for the user and for himself, shown in the HUD.

An artifact is one self-contained file in `data/artifacts` on the desktop: an HTML page (a report, a table,
a chart, a small tool), an SVG drawing or a Markdown document. Jarvis writes and updates them there without
an approval (an allow rule for that folder only), and the HUD lists them and opens one in a sandboxed frame
that has no access to the page, so a script in an artifact never sees the user's token.

A run's artifacts are the files it created or changed: the folder is compared before and after the run.

Live pages are artifacts kept in the repo (`web/pages`, the same on both computers) whose data lives in the vault:
a page names its file in `<script type="application/json" id="jarvis-data" data-source="<vault path>.json">`, the
Brain fills that tag with the file's current text when it serves the page, and the page saves a change (a tick)
by posting the whole data to the HUD, which writes it back (`save_data`). Jarvis updates the same file when asked
(an allow rule for that file only), so the study plan is one JSON file that both he and the page keep current.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

KINDS: Final = {".html": "html", ".svg": "svg", ".md": "markdown"}
NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}\.(html|svg|md)$")
MAX_BYTES: Final = 2_000_000
TITLE_RE: Final = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
HEADING_RE: Final = re.compile(r"^#\s+(.+)$", re.MULTILINE)
DATA_RE: Final = re.compile(
    r'(<script type="application/json" id="jarvis-data" data-source="([^"<>]+)">)(.*?)(</script>)', re.DOTALL)
SOURCE_RE: Final = re.compile(r"^[^:*?<>|\\]+\.json$")
MAX_DATA_BYTES: Final = 1_000_000


@dataclass(frozen=True, slots=True)
class LivePage:
    name: str
    title: str
    source: str  # the vault-relative data file


def data_source(text: str) -> str | None:
    found = DATA_RE.search(text)
    return found[2] if found and SOURCE_RE.match(found[2]) else None


def source_path(vault: Path, source: str) -> Path | None:
    """The data file inside the vault; None for anything that leaves it."""
    if not SOURCE_RE.match(source) or ".." in Path(source).parts:
        return None
    path = (vault / source).resolve()
    return path if vault.resolve() in path.parents else None


def with_data(text: str, vault: Path | None) -> str:
    """The page with its data tag filled from the vault (empty when the file is missing)."""
    found = DATA_RE.search(text)
    if found is None:
        return text
    path = source_path(vault, found[2]) if vault is not None else None
    data = path.read_text(encoding="utf-8") if path is not None and path.is_file() else ""
    safe = data.replace("</", "<\\/")  # never closes the script tag early
    return text[:found.start(3)] + safe + text[found.end(3):]


def save_data(text: str, vault: Path, data: object) -> Path:
    """Write a live page's data back to its vault file; raises ValueError when it cannot."""
    source = data_source(text)
    path = source_path(vault, source) if source else None
    if path is None:
        raise ValueError("this page has no data file")
    body = json.dumps(data, ensure_ascii=False, indent=1)
    if len(body.encode("utf-8")) > MAX_DATA_BYTES:
        raise ValueError("the data is too large")
    tmp = path.with_suffix(".tmp")
    tmp.write_text(body, encoding="utf-8")
    tmp.replace(path)
    return path


def live_pages(folder: Path) -> list[LivePage]:
    pages = []
    for path in sorted(_files(folder)):
        text = path.read_text(encoding="utf-8", errors="replace")
        source = data_source(text)
        if source:
            pages.append(LivePage(path.name, _title(path, text), source))
    return pages


def live_instructions(pages: list[LivePage]) -> str:
    if not pages:
        return ""
    listed = "; ".join(f"{p.title} shows the vault file {p.source}" for p in pages)
    return (f"Live pages: {listed}. To update one, edit that JSON file in place and keep its structure (the page "
            "reads every field); you may edit those files without asking. The user ticks items on the page too, "
            "so read the file before changing it.")


@dataclass(frozen=True, slots=True)
class Artifact:
    name: str  # the file name, like "job-search-report.html"
    title: str
    kind: str  # "html", "svg" or "markdown"
    size: int
    updated: float

    def to_json(self) -> dict[str, object]:
        return asdict(self)


def instructions(folder: Path) -> str:
    """For the system prompt; no quotes, ampersands, angle brackets or percent signs (a cmd.exe line)."""
    return (
        f"Artifacts: when an answer works better as a page than as chat text, such as a report, a comparison "
        f"table, a chart, a plan, a checklist or a small interactive tool, make it an artifact: one file in "
        f"{folder}, named in short kebab-case ending in .html, .svg or .md. You may write there without asking. "
        "An HTML artifact is one self-contained page: a title element, inline CSS and JavaScript, no external "
        "scripts, fonts, images or network requests, readable on a dark background. Use Markdown for "
        "documents that are mostly text. To change an artifact, edit its file instead of making a new one; "
        "Glob that folder when the user refers to an earlier artifact. Artifacts are also your own workspace "
        "for anything you will reuse. After making one, answer in a few lines and name the file, since the "
        "interface shows it to the user. Artifacts are not memory: lasting facts still go in your memory note."
    )


def allow_rule(folder: Path, tool: str = "Edit") -> str:
    """A Claude Code allow rule for `tool` anywhere in `folder`. On Windows the absolute form is //c/Users/…,
    with the drive letter in lower case and no colon (tested: //C:/… and /C:/… do not match)."""
    posix = folder.resolve().as_posix()
    match = re.match(r"^([A-Za-z]):/(.*)$", posix)
    path = f"/{match[1].lower()}/{match[2]}" if match else posix
    return f"{tool}(/{path}/**)"


def _title(path: Path, text: str) -> str:
    found = TITLE_RE.search(text) if path.suffix in (".html", ".svg") else HEADING_RE.search(text)
    title = html.unescape(re.sub(r"\s+", " ", found[1])).strip() if found else ""
    return title[:120] or path.stem.replace("-", " ")


def _files(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return [p for p in folder.iterdir() if p.is_file() and NAME_RE.match(p.name)]


def list_artifacts(folder: Path, builtin: Path | None = None) -> list[Artifact]:
    """Newest first; built-in pages (web/pages) after Jarvis's own, unless he has one of the same name."""
    items = []
    own = {p.name for p in _files(folder)}
    for path in [*_files(folder), *(p for p in _files(builtin) if p.name not in own)] if builtin else _files(folder):
        stat = path.stat()
        head = path.read_text(encoding="utf-8", errors="replace")[:20000] if stat.st_size <= MAX_BYTES else ""
        items.append(Artifact(path.name, _title(path, head), KINDS[path.suffix], stat.st_size, stat.st_mtime))
    return sorted(items, key=lambda a: a.updated, reverse=True)


def read_artifact(folder: Path, name: str, builtin: Path | None = None) -> tuple[Artifact, str] | None:
    """The artifact and its text (Jarvis's own first, then a built-in page); None for a bad or unknown name, or a
    file that is too large."""
    if not NAME_RE.match(name):
        return None
    path = folder / name
    if not path.is_file() and builtin is not None:
        path = builtin / name
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    stat = path.stat()
    return Artifact(name, _title(path, text), KINDS[path.suffix], stat.st_size, stat.st_mtime), text


def snapshot(folder: Path | None) -> dict[str, tuple[float, int]]:
    if folder is None:
        return {}
    return {p.name: (p.stat().st_mtime, p.stat().st_size) for p in _files(folder)}


def changed(before: dict[str, tuple[float, int]], after: dict[str, tuple[float, int]]) -> tuple[str, ...]:
    """The artifacts created or changed between two snapshots, in name order."""
    return tuple(sorted(name for name, stamp in after.items() if before.get(name) != stamp))
