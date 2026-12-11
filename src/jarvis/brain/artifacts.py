"""Artifacts: pages Jarvis makes for the user and for himself, shown in the HUD.

An artifact is one self-contained file in the vault folder `02_Projects/Jarvis/Artifacts` (synced between the
computers by the vault's git sync; `data/artifacts` only when there is no vault): an HTML page (a report, a table,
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
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Final

KINDS: Final = {".html": "html", ".svg": "svg", ".md": "markdown",
                ".docx": "docx", ".xlsx": "xlsx", ".pptx": "pptx", ".pdf": "pdf"}
FILE_KINDS: Final = frozenset({"docx", "xlsx", "pptx", "pdf"})  # made by documents.py; downloaded, not shown
NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}\.(html|svg|md|docx|xlsx|pptx|pdf)$")
FILE_MAX_BYTES: Final = 50_000_000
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
    kind: str  # "html", "svg", "markdown", or a file to download: "docx", "xlsx", "pptx", "pdf"
    size: int
    updated: float

    def to_json(self) -> dict[str, object]:
        return asdict(self)


FILE_INSTRUCTIONS: Final = (
    "Files: when the user wants a Word, Excel, PowerPoint or PDF file, or one would serve them better than a page "
    "(something to submit, print, send or edit in Office), write the content as a Markdown artifact first and then "
    "call the make_file tool with that artifact's name and the format docx, xlsx, pptx or pdf; the file is made next "
    "to it under the same name, and the interface gives the user a download button. Word: headings, lists, tables, "
    "bold, links; a line of three dashes starts a new page. Excel: every Markdown table becomes a sheet named by "
    "the heading above it; write plain numbers, percents, money like 4,500 or 12.50 dollars as written, ISO dates, "
    "and formulas starting with an equals sign using cell references (A1, B2:B9). PowerPoint: a level 1 or 2 "
    "heading or a line of three dashes starts a slide, the heading is its title, keep each slide to a few short "
    "bullets or one table, and a paragraph starting with Notes: becomes the speaker notes. PDF: from a Markdown "
    "artifact (equations are typeset, so prefer PDF for math) or from an HTML artifact for a designed page. Hebrew "
    "is set right to left by itself. To change a file, edit its Markdown and call make_file again. In Word and "
    "PowerPoint equations stay as LaTeX text, so for math-heavy work make a PDF.")


def instructions(folder: Path, files: bool = False) -> str:
    """For the system prompt; no quotes, ampersands, angle brackets or percent signs (a cmd.exe line)."""
    return (FILE_INSTRUCTIONS + " " if files else "") + (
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


VAULT_FOLDER: Final = Path("02_Projects") / "Jarvis" / "Artifacts"  # where the shared artifacts live in the vault
MOVED_MARKER: Final = ".moved-to-vault"


def shared_folder(vault: Path | None, local: Path) -> Path:
    """The artifacts folder: inside the vault, so the vault's git sync carries it to the other computer; the
    computer's own `data/artifacts` only when it has no vault."""
    return vault / VAULT_FOLDER if vault is not None else local


def migrate(old: Path, new: Path, origin: str) -> list[str]:
    """Copy a computer's old private artifacts into the shared folder, once (a marker file in `old`), and never
    overwrite: a file already there with other content comes across as `<name>-<origin>.<ext>`. Nothing is deleted
    from `old`. Returns the names copied."""
    marker = old / MOVED_MARKER
    if not old.is_dir() or marker.exists() or old.resolve() == new.resolve():
        return []
    new.mkdir(parents=True, exist_ok=True)
    copied = []
    for path in sorted(_files(old)):
        target = new / path.name
        if target.exists():
            if target.read_bytes() == path.read_bytes():
                continue
            target = new / f"{path.stem}-{origin}{path.suffix}"
            if target.exists() or not NAME_RE.match(target.name):
                continue
        shutil.copy2(path, target)
        copied.append(target.name)
    marker.write_text(f"copied to {new} ({len(copied)} file(s)); this folder is no longer used\n", encoding="utf-8")
    return copied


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
        kind = KINDS[path.suffix]
        if kind in FILE_KINDS:
            items.append(Artifact(path.name, path.name, kind, stat.st_size, stat.st_mtime))
            continue
        head = path.read_text(encoding="utf-8", errors="replace")[:20000] if stat.st_size <= MAX_BYTES else ""
        items.append(Artifact(path.name, _title(path, head), kind, stat.st_size, stat.st_mtime))
    return sorted(items, key=lambda a: a.updated, reverse=True)


def read_artifact(folder: Path, name: str, builtin: Path | None = None) -> tuple[Artifact, str] | None:
    """The artifact and its text (Jarvis's own first, then a built-in page); None for a bad or unknown name, or a
    file that is too large."""
    if not NAME_RE.match(name) or KINDS[Path(name).suffix] in FILE_KINDS:
        return None
    path = folder / name
    if not path.is_file() and builtin is not None:
        path = builtin / name
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        return None
    text = path.read_text(encoding="utf-8", errors="replace")
    stat = path.stat()
    return Artifact(name, _title(path, text), KINDS[path.suffix], stat.st_size, stat.st_mtime), text


def file_path(folder: Path, name: str) -> Path | None:
    """A made file (docx, xlsx, pptx, pdf) to download; None for any other name."""
    if not NAME_RE.match(name) or KINDS[Path(name).suffix] not in FILE_KINDS:
        return None
    path = folder / name
    return path if path.is_file() and path.stat().st_size <= FILE_MAX_BYTES else None


def snapshot(folder: Path | None) -> dict[str, tuple[float, int]]:
    if folder is None:
        return {}
    return {p.name: (p.stat().st_mtime, p.stat().st_size) for p in _files(folder)}


def changed(before: dict[str, tuple[float, int]], after: dict[str, tuple[float, int]]) -> tuple[str, ...]:
    """The artifacts created or changed between two snapshots, in name order."""
    return tuple(sorted(name for name, stamp in after.items() if before.get(name) != stamp))
