"""Office files and PDFs from Jarvis's artifacts: Word, Excel, PowerPoint and PDF, made by the Brain.

Jarvis writes the content as a Markdown artifact (he is good at Markdown, and the source stays readable and
editable) and calls the `make_file` tool; the Brain turns it into the file next to it in `data/artifacts`:

- docx: headings, paragraphs, bold/italic/code, links, bullet and numbered lists, quotes, tables, code blocks;
  a `---` line starts a new page.
- xlsx: every Markdown table becomes a sheet, named by the heading above it. Numbers, percents, money and ISO
  dates become real values; a cell that starts with `=` is a formula. Bold header, filter, frozen top row.
- pptx: a `---` line or a level 1-2 heading starts a new slide; its first heading is the title, lists become
  bullets (indented by nesting), a table becomes a table, and a paragraph starting with "Notes:" becomes the
  speaker notes. A first slide with only a title and a line is a title slide.
- pdf: from a Markdown artifact (equations typeset with the KaTeX the Brain already serves) or from an HTML one,
  printed by Edge headless with no network.

Hebrew paragraphs, cells and slides are right-to-left. No code from Jarvis runs here: the Brain only reads
Markdown or prints a page, so making a file needs no approval.
"""

from __future__ import annotations

import datetime as dt
import html
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from markdown_it import MarkdownIt

FORMATS: Final = ("docx", "xlsx", "pptx", "pdf")
HEBREW_RE: Final = re.compile(r"[\u0590-\u05FF]")
NUMBER_RE: Final = re.compile(r"^[-+]?(\d{1,3}(,\d{3})+|\d+)(\.\d+)?$")
MONEY_RE: Final = re.compile(r"^([$€£₪])\s?([-+]?[\d,]*\.?\d+)$|^([-+]?[\d,]*\.?\d+)\s?([$€£₪])$")
DATE_RE: Final = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SHEET_BAD_RE: Final = re.compile(r"[\[\]:*?/\\]")
EDGE_PATHS: Final = (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                     r"C:\Program Files\Microsoft\Edge\Application\msedge.exe")
KATEX_DIR: Final = Path(__file__).resolve().parents[3] / "web" / "vendor" / "katex"
PDF_SECONDS: Final = 90


class FileError(Exception):
    """The file could not be made; the message goes back to Jarvis."""


# ---- Markdown as blocks -----------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class Run:
    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False
    href: str = ""


@dataclass(slots=True)
class Block:
    kind: str  # heading, paragraph, item, quote, code, table, rule
    runs: list[Run] = field(default_factory=list)
    level: int = 0  # heading level, or list nesting (0 = top)
    ordered: bool = False
    rows: list[list[list[Run]]] = field(default_factory=list)
    text: str = ""  # code

    @property
    def plain(self) -> str:
        return "".join(r.text for r in self.runs)


def plain(runs: Sequence[Run]) -> str:
    return "".join(r.text for r in runs)


def _runs(token: Any) -> list[Run]:
    runs: list[Run] = []
    bold = italic = 0
    href = ""
    for child in token.children or []:
        kind = child.type
        if kind == "text":
            runs.append(Run(child.content, bold > 0, italic > 0, False, href))
        elif kind == "code_inline":
            runs.append(Run(child.content, bold > 0, italic > 0, True, href))
        elif kind in ("softbreak", "hardbreak"):
            runs.append(Run("\n" if kind == "hardbreak" else " ", bold > 0, italic > 0, False, href))
        elif kind == "strong_open":
            bold += 1
        elif kind == "strong_close":
            bold -= 1
        elif kind == "em_open":
            italic += 1
        elif kind == "em_close":
            italic -= 1
        elif kind == "link_open":
            href = str(child.attrs.get("href", ""))
        elif kind == "link_close":
            href = ""
        elif kind == "image":
            runs.append(Run(child.content or "[image]", bold > 0, italic > 0))
    merged: list[Run] = []
    for run in runs:  # joins neighbours with the same look, so a docx paragraph is a few runs, not dozens
        if merged and (merged[-1].bold, merged[-1].italic, merged[-1].code, merged[-1].href) == (
                run.bold, run.italic, run.code, run.href):
            merged[-1] = Run(merged[-1].text + run.text, run.bold, run.italic, run.code, run.href)
        else:
            merged.append(run)
    return merged


MATH_RE: Final = re.compile(r"\$\$.+?\$\$|\\\(.+?\\\)|\\\[.+?\\\]", re.DOTALL)
MATH_ESCAPE_RE: Final = re.compile(r"([\\_*])")


def guard_math(text: str) -> str:
    r"""Equations survive Markdown as written: inside them every backslash, underscore and asterisk is escaped,
    so `\( x_1 \, y \)` comes out of the parser unchanged instead of losing its backslashes or turning
    italic."""
    return MATH_RE.sub(lambda m: MATH_ESCAPE_RE.sub(r"\\\1", m[0]), text)


def markdown() -> MarkdownIt:
    return MarkdownIt("commonmark").enable(["table", "strikethrough"])


def parse(text: str) -> list[Block]:
    tokens = markdown().parse(guard_math(text))
    blocks: list[Block] = []
    lists: list[bool] = []  # ordered? for each open list
    quote = 0
    table: list[list[list[Run]]] | None = None
    row: list[list[Run]] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        kind = token.type
        if kind in ("bullet_list_open", "ordered_list_open"):
            lists.append(kind == "ordered_list_open")
        elif kind in ("bullet_list_close", "ordered_list_close"):
            lists.pop()
        elif kind == "blockquote_open":
            quote += 1
        elif kind == "blockquote_close":
            quote -= 1
        elif kind == "heading_open":
            blocks.append(Block("heading", _runs(tokens[i + 1]), level=int(token.tag[1])))
            i += 2
        elif kind == "paragraph_open" and table is None:
            runs = _runs(tokens[i + 1])
            if lists:
                blocks.append(Block("item", runs, level=len(lists) - 1, ordered=lists[-1]))
            else:
                blocks.append(Block("quote" if quote else "paragraph", runs))
            i += 2
        elif kind in ("fence", "code_block"):
            blocks.append(Block("code", text=token.content.rstrip("\n")))
        elif kind == "hr":
            blocks.append(Block("rule"))
        elif kind == "table_open":
            table = []
        elif kind == "tr_open":
            row = []
        elif kind in ("th_open", "td_open"):
            row.append(_runs(tokens[i + 1]))
            i += 2
        elif kind == "tr_close" and table is not None:
            table.append(row)
        elif kind == "table_close" and table is not None:
            blocks.append(Block("table", rows=table))
            table = None
        i += 1
    return blocks


def is_hebrew(text: str) -> bool:
    return bool(HEBREW_RE.search(text))


PPR_AFTER_BIDI: Final = ("w:adjustRightInd", "w:snapToGrid", "w:spacing", "w:ind", "w:contextualSpacing",
                         "w:mirrorIndents", "w:suppressOverlap", "w:jc", "w:textDirection", "w:textAlignment",
                         "w:textboxTightWrap", "w:outlineLvl", "w:divId", "w:cnfStyle", "w:rPr", "w:sectPr",
                         "w:pPrChange")


# ---- Word --------------------------------------------------------------------------------------------------------
def to_docx(blocks: list[Block], out: Path) -> None:
    from docx import Document
    from docx.enum.text import WD_BREAK
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt, RGBColor

    doc = Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Arial"
    normal.font.size = Pt(11)
    fonts = normal.element.get_or_add_rPr().get_or_add_rFonts()
    fonts.set(qn("w:cs"), "Arial")  # the complex-script font, which Hebrew uses

    def rtl(paragraph: Any) -> None:
        # A right-to-left paragraph: its start is the right edge, so it needs no alignment of its own (Word reads
        # "right" in a bidi paragraph as the far side). w:bidi has a fixed place among the paragraph properties.
        paragraph._p.get_or_add_pPr().insert_element_before(OxmlElement("w:bidi"), *PPR_AFTER_BIDI)
        for run in paragraph.runs:
            run.font.rtl = True

    def link(paragraph: Any, run: Run) -> None:
        rel = paragraph.part.relate_to(run.href, "http://schemas.openxmlformats.org/officeDocument/2006/"
                                       "relationships/hyperlink", is_external=True)
        hyper = OxmlElement("w:hyperlink")
        hyper.set(qn("r:id"), rel)
        r = OxmlElement("w:r")
        props = OxmlElement("w:rPr")
        for tag, value in (("w:color", "0563C1"), ("w:u", "single")):
            element = OxmlElement(tag)
            element.set(qn("w:val"), value)
            props.append(element)
        if run.bold:
            props.insert(0, OxmlElement("w:b"))
            props.insert(1, OxmlElement("w:bCs"))
        r.append(props)
        t = OxmlElement("w:t")
        t.text = run.text
        t.set(qn("xml:space"), "preserve")
        r.append(t)
        hyper.append(r)
        paragraph._p.append(hyper)

    def fill(paragraph: Any, runs: Sequence[Run]) -> None:
        for run in runs:
            if run.href and run.href.startswith(("http://", "https://", "mailto:")):
                link(paragraph, run)
                continue
            part = paragraph.add_run(run.text)
            part.bold, part.italic = run.bold or None, run.italic or None
            part.font.cs_bold, part.font.cs_italic = run.bold or None, run.italic or None  # what Hebrew uses
            if run.code:
                part.font.name = "Consolas"
                part.font.color.rgb = RGBColor(0x40, 0x40, 0x40)
        if is_hebrew(plain(runs)):
            rtl(paragraph)

    first_heading = ""
    for block in blocks:
        if block.kind == "heading":
            first_heading = first_heading or block.plain
            fill(doc.add_heading(level=min(block.level, 4) if block.level > 1 or blocks[0] is not block else 0),
                 block.runs)
        elif block.kind == "paragraph":
            fill(doc.add_paragraph(), block.runs)
        elif block.kind == "quote":
            fill(doc.add_paragraph(style="Quote"), block.runs)
        elif block.kind == "item":
            style = ("List Number" if block.ordered else "List Bullet") + (f" {block.level + 1}" if block.level else "")
            fill(doc.add_paragraph(style=style if block.level < 3 else style.rsplit(" ", 1)[0] + " 3"), block.runs)
        elif block.kind == "code":
            paragraph = doc.add_paragraph()
            part = paragraph.add_run(block.text)
            part.font.name = "Consolas"
            part.font.size = Pt(9.5)
        elif block.kind == "rule":
            doc.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
        elif block.kind == "table" and block.rows:
            width = max(len(r) for r in block.rows)
            grid = doc.add_table(rows=len(block.rows), cols=width, style="Table Grid")
            hebrew = any(is_hebrew(plain(c)) for r in block.rows for c in r)
            if hebrew:
                grid._tbl.tblPr.append(OxmlElement("w:bidiVisual"))
            for y, cells in enumerate(block.rows):
                for x in range(width):
                    paragraph = grid.cell(y, x).paragraphs[0]
                    runs = cells[x] if x < len(cells) else []
                    fill(paragraph, [Run(r.text, r.bold or y == 0, r.italic, r.code, r.href) for r in runs])
            doc.add_paragraph()
    doc.core_properties.title = first_heading[:200]
    doc.save(str(out))


# ---- Excel -------------------------------------------------------------------------------------------------------
def cell_value(text: str) -> tuple[object, str | None]:
    """A cell's value and number format from its Markdown text."""
    value = text.strip()
    if not value:
        return None, None
    if value.startswith("="):
        return value, None
    bare = value.replace(" ", "")
    if NUMBER_RE.match(bare):
        number = float(bare.replace(",", ""))
        whole = number.is_integer() and "." not in bare
        return (int(number) if whole else number), ("#,##0" if "," in bare and whole else
                                                    "#,##0.00" if "," in bare else None)
    if bare.endswith("%") and NUMBER_RE.match(bare[:-1]):
        return float(bare[:-1].replace(",", "")) / 100, "0%" if "." not in bare else "0.0%"
    money = MONEY_RE.match(bare)
    if money:
        symbol = money[1] or money[4]
        amount = float((money[2] or money[3]).replace(",", ""))
        return amount, f'"{symbol}"#,##0.00' if money[1] else f'#,##0.00"{symbol}"'
    if DATE_RE.match(value):
        try:
            return dt.date.fromisoformat(value), "yyyy-mm-dd"
        except ValueError:
            pass
    return value, None


def to_xlsx(blocks: list[Block], out: Path) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    tables: list[tuple[str, list[list[str]]]] = []
    heading = ""
    for block in blocks:
        if block.kind == "heading":
            heading = block.plain
        elif block.kind == "table" and block.rows:
            tables.append((heading, [[plain(c) for c in r] for r in block.rows]))
            heading = ""
    if not tables:
        raise FileError("no Markdown table found: an Excel file is made from tables (one sheet per table)")
    book = Workbook()
    book.remove(book.active)
    used: set[str] = set()
    for number, (title, rows) in enumerate(tables, 1):
        name = SHEET_BAD_RE.sub(" ", title).strip()[:31] or f"Sheet{number}"
        base, n = name, 2
        while name.lower() in used:
            name = f"{base[:28]} {n}"
            n += 1
        used.add(name.lower())
        sheet = book.create_sheet(name)
        widths: dict[int, int] = {}
        for y, cells in enumerate(rows, 1):
            for x, text in enumerate(cells, 1):
                value, fmt = (text, None) if y == 1 else cell_value(text)
                cell = sheet.cell(row=y, column=x, value=value)
                if fmt:
                    cell.number_format = fmt
                if y == 1:
                    cell.font = Font(bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", fgColor="1F4E78")
                    cell.alignment = Alignment(vertical="center", wrap_text=True)
                widths[x] = max(widths.get(x, 0), min(len(text), 60))
        for x, width in widths.items():
            sheet.column_dimensions[get_column_letter(x)].width = max(8, width + 2)
        sheet.freeze_panes = "A2"
        if len(rows) > 1:
            sheet.auto_filter.ref = sheet.dimensions
        if any(is_hebrew(t) for r in rows for t in r):
            sheet.sheet_view.rightToLeft = True
    book.save(str(out))


# ---- PowerPoint --------------------------------------------------------------------------------------------------
def slides_of(blocks: list[Block]) -> list[list[Block]]:
    slides: list[list[Block]] = [[]]
    for block in blocks:
        if block.kind == "rule":
            slides.append([])
            continue
        if block.kind == "heading" and block.level <= 2 and any(b.kind != "heading" for b in slides[-1]):
            slides.append([])
        slides[-1].append(block)
    return [s for s in slides if s]


def to_pptx(blocks: list[Block], out: Path) -> None:
    from pptx import Presentation
    from pptx.enum.text import MSO_AUTO_SIZE, PP_ALIGN
    from pptx.util import Inches, Pt

    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)

    def rtl(paragraph: Any, text: str) -> None:
        if is_hebrew(text):
            paragraph.alignment = PP_ALIGN.RIGHT
            paragraph._p.get_or_add_pPr().set("rtl", "1")
            for run in paragraph.runs:
                run._r.get_or_add_rPr().set("lang", "he-IL")

    def numbered(paragraph: Any) -> None:
        from pptx.oxml.ns import qn as pqn
        from pptx.oxml.xmlchemy import OxmlElement as PElement
        props = paragraph._p.get_or_add_pPr()
        for old in props.findall(pqn("a:buNone")):
            props.remove(old)
        number = PElement("a:buAutoNum")
        number.set("type", "arabicPeriod")
        props.append(number)
        props.set("marL", str(342900 * (paragraph.level + 1)))
        props.set("indent", "-342900")

    def write_lines(frame: Any, lines: Sequence[Block], size: int) -> None:
        first = True
        for block in lines:
            paragraph = frame.paragraphs[0] if first else frame.add_paragraph()
            first = False
            runs = [Run(block.text, code=True)] if block.kind == "code" else block.runs
            fill(paragraph, runs, size)
            paragraph.level = min(block.level, 4) if block.kind == "item" else 0
            if block.kind == "item" and block.ordered:
                numbered(paragraph)

    def fill(paragraph: Any, runs: Sequence[Run], size: int | None = None) -> None:
        for run in runs:
            part = paragraph.add_run()
            part.text = run.text
            part.font.bold, part.font.italic = run.bold or None, run.italic or None
            if run.code:
                part.font.name = "Consolas"
            if size:
                part.font.size = Pt(size)
            if run.href.startswith(("http://", "https://")):
                part.hyperlink.address = run.href
        rtl(paragraph, plain(runs))

    slides = slides_of(blocks)
    if not slides:
        raise FileError("the Markdown has no content for slides")
    for number, content in enumerate(slides):
        headings = [b for b in content if b.kind == "heading"]
        notes = [b for b in content if b.kind == "paragraph" and b.plain.lower().startswith("notes:")]
        body = [b for b in content if b.kind != "heading" and b not in notes]
        title = headings[0] if headings else None
        if number == 0 and len(body) <= 1 and all(b.kind == "paragraph" for b in body):
            slide = deck.slides.add_slide(deck.slide_layouts[0])  # the title slide
            if title:
                fill(slide.shapes.title.text_frame.paragraphs[0], title.runs)
            subtitle = slide.placeholders[1].text_frame
            if body or len(headings) > 1:
                fill(subtitle.paragraphs[0], body[0].runs if body else headings[1].runs)
        else:
            table = next((b for b in body if b.kind == "table" and b.rows), None)
            slide = deck.slides.add_slide(deck.slide_layouts[5 if table else 1])
            if title:
                fill(slide.shapes.title.text_frame.paragraphs[0], title.runs)
            elif slide.shapes.title is not None:
                slide.shapes.title.text_frame.text = " "
            lines = [b for b in body if b.kind in ("paragraph", "item", "quote", "code")]
            count = sum(max(1, len(b.plain) // 90 + 1) for b in lines)
            size = 24 if count <= 6 else 20 if count <= 9 else 16 if count <= 13 else 13
            if table:
                width = max(len(r) for r in table.rows)
                row_height = Inches(0.4)
                shape = slide.shapes.add_table(len(table.rows), width, Inches(0.6), Inches(1.6),
                                               Inches(12.1), row_height * len(table.rows))
                for y, cells in enumerate(table.rows):
                    for x in range(width):
                        frame = shape.table.cell(y, x).text_frame
                        fill(frame.paragraphs[0], cells[x] if x < len(cells) else [], 14 if len(table.rows) > 8 else 16)
                if lines:  # the rest of the slide goes under the table
                    top = Inches(1.9) + row_height * len(table.rows)
                    box = slide.shapes.add_textbox(Inches(0.6), top, Inches(12.1), Inches(7.2) - top)
                    box.text_frame.word_wrap = True
                    write_lines(box.text_frame, lines, min(size, 18))
            else:
                frame = slide.placeholders[1].text_frame
                frame.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
                write_lines(frame, lines, size)
        if notes:
            slide.notes_slide.notes_text_frame.text = "\n".join(n.plain[6:].strip() for n in notes)
    deck.save(str(out))


# ---- PDF ---------------------------------------------------------------------------------------------------------
PdfPrinter = Callable[[Path, Path, bool], None]  # (page, out, local files allowed)

PAGE_CSS: Final = """
body { font-family: "Segoe UI", Arial, sans-serif; font-size: 11pt; line-height: 1.5; color: #111; margin: 0; }
p, li, h1, h2, h3, h4, h5, h6, td, th, blockquote { text-align: start; }
h1 { font-size: 20pt; margin: 0 0 8pt; } h2 { font-size: 15pt; margin: 14pt 0 6pt; } h3 { font-size: 12.5pt; }
table { border-collapse: collapse; margin: 8pt 0; } th, td { border: 1px solid #999; padding: 3pt 7pt; }
th { background: #e8eef5; } code { font-family: Consolas, monospace; background: #f2f2f2; padding: 0 2pt; }
pre { background: #f5f5f5; padding: 8pt; white-space: pre-wrap; font-size: 9.5pt; direction: ltr; }
blockquote { border-inline-start: 3px solid #bbb; margin: 0; padding-inline-start: 10pt; color: #444; }
hr { break-after: page; border: 0; }
@page { size: A4; margin: 18mm 16mm; }
"""


# Each block, list and table takes the direction of its first letter, so Hebrew reads right to left whole.
DIRECTION: Final = ('<script>for (const e of document.querySelectorAll("p,li,ul,ol,h1,h2,h3,h4,h5,h6,blockquote,'
                    'table")) e.dir = "auto";</script>')


def markdown_page(text: str, title: str) -> str:
    body = markdown().render(guard_math(text))
    katex = KATEX_DIR.as_uri()
    math = (f'<link rel="stylesheet" href="{katex}/katex.min.css">'
            f'<script src="{katex}/katex.min.js"></script><script src="{katex}/contrib/auto-render.min.js"></script>'
            '<script>renderMathInElement(document.body, {delimiters: [{left: "$$", right: "$$", display: true},'
            '{left: "\\\\(", right: "\\\\)", display: false}, {left: "\\\\[", right: "\\\\]", display: true}],'
            'throwOnError: false});</script>') if (KATEX_DIR / "katex.min.js").exists() else ""
    return (f'<!doctype html><html><head><meta charset="utf-8"><title>{html.escape(title)}</title>'
            f"<style>{PAGE_CSS}</style></head><body>{body}{DIRECTION}{math}</body></html>")


def find_edge() -> str | None:
    found = shutil.which("msedge")
    return found or next((p for p in EDGE_PATHS if os.path.isfile(p)), None)


def edge_printer(edge: str) -> PdfPrinter:
    def print_pdf(page: Path, out: Path, local_files: bool) -> None:
        with tempfile.TemporaryDirectory(prefix="jarvis-pdf-", ignore_cleanup_errors=True) as profile:
            args = [edge, "--headless", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                    "--no-pdf-header-footer", f"--user-data-dir={profile}",
                    "--host-resolver-rules=MAP * ~NOTFOUND",  # no network: the page prints from what it holds
                    "--virtual-time-budget=5000", f"--print-to-pdf={out}"]
            if local_files:  # our own Markdown page, which loads KaTeX and its fonts from web/vendor
                args.append("--allow-file-access-from-files")
            subprocess.run([*args, page.as_uri()], capture_output=True, timeout=PDF_SECONDS,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False)
            wait_for_file(out)  # msedge.exe hands the work to another process and returns at once
    return print_pdf


def wait_for_file(out: Path, seconds: float = PDF_SECONDS, step: float = 0.4) -> None:
    """Until `out` exists and its size holds still between two looks (Edge has finished writing it)."""
    deadline = time.monotonic() + seconds
    last = -1
    while time.monotonic() < deadline:
        size = out.stat().st_size if out.is_file() else -1
        if size > 0 and size == last:
            return
        last = size
        time.sleep(step)


def to_pdf(source: Path, out: Path, printer: PdfPrinter) -> None:
    out.unlink(missing_ok=True)
    if source.suffix == ".html":
        printer(source, out, False)
    else:
        text = source.read_text(encoding="utf-8")
        title = next((b.plain for b in parse(text) if b.kind == "heading"), source.stem)
        with tempfile.TemporaryDirectory(prefix="jarvis-md-") as folder:
            page = Path(folder) / "page.html"
            page.write_text(markdown_page(text, title), encoding="utf-8")
            printer(page, out, True)
    if not out.is_file() or out.stat().st_size < 500:
        raise FileError("Edge did not print the PDF")


# ---- the tool ------------------------------------------------------------------------------------------------------
def make(folder: Path, source: str, fmt: str, printer: PdfPrinter | None = None) -> Path:
    """Make `<source stem>.<fmt>` next to the Markdown (or, for a PDF, HTML) artifact `source`."""
    from jarvis.brain.artifacts import NAME_RE

    fmt = fmt.strip().lower().lstrip(".")
    if fmt not in FORMATS:
        raise FileError(f"format must be one of {', '.join(FORMATS)}")
    name = source.strip()
    if not NAME_RE.match(name) or not name.endswith((".md", ".html")):
        raise FileError("source must be the file name of a .md artifact (or .html, for a PDF) in the artifacts folder")
    if name.endswith(".html") and fmt != "pdf":
        raise FileError("an HTML artifact can only become a PDF; write the content as a .md artifact instead")
    path = folder / name
    if not path.is_file():
        raise FileError(f"there is no artifact {name}; write it first")
    out = folder / f"{path.stem}.{fmt}"
    tmp = folder / f"{path.stem}.part.{fmt}"
    try:
        if fmt == "pdf":
            if printer is None:
                edge = find_edge()
                if edge is None:
                    raise FileError("Microsoft Edge is not installed here, so PDFs cannot be printed")
                printer = edge_printer(edge)
            to_pdf(path, tmp, printer)
        else:
            blocks = parse(path.read_text(encoding="utf-8"))
            {"docx": to_docx, "xlsx": to_xlsx, "pptx": to_pptx}[fmt](blocks, tmp)
        try:
            tmp.replace(out)
        except PermissionError as exc:
            raise FileError(f"{out.name} is open in another program; close it and try again") from exc
    finally:
        tmp.unlink(missing_ok=True)
    return out
