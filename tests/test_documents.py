"""Files from artifacts (documents.py): Markdown into Word, Excel, PowerPoint and PDF, the make_file route, the
download route, and files sent on Telegram. PDFs are printed by a fake printer: no Edge in unit tests."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent
from test_telegram import ME, FakeBot, text_update

from jarvis.brain import artifacts, documents, status
from jarvis.brain.app import create_app
from jarvis.brain.approvals import ApprovalStore
from jarvis.brain.conversations import ConversationStore
from jarvis.brain.tasks import RunResult, TaskQueue
from jarvis.brain.telegram_channel import BotApi, TelegramChannel

AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "s" * 40

REPORT = r"""# דוח חודשי

פסקה בעברית עם **מודגש** וקישור ל-[Google](https://google.com).

## Summary

- First point
  - nested point
1. one
2. two

Equation: \( x_1 \, y \) and $$ \int_0^1 x^2 \, dx $$

---

## הוצאות

| פריט | סכום | אחוז | תאריך |
|---|---|---|---|
| שכירות | ₪4,500 | 45% | 2026-12-01 |
| סה"כ | =B2+B3 | | |

## Sales

| Month | Units | Price |
|---|---|---|
| Jan | 1,200 | $12.50 |

Notes: say the numbers slowly.
"""


def folder_with(tmp_path: Path, name: str = "monthly-report.md", text: str = REPORT) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(text, encoding="utf-8")
    return tmp_path


def test_markdown_becomes_blocks_and_equations_survive() -> None:
    blocks = documents.parse(REPORT)
    kinds = [b.kind for b in blocks]
    assert kinds[:2] == ["heading", "paragraph"] and "rule" in kinds and kinds.count("table") == 2
    items = [(b.plain, b.level, b.ordered) for b in blocks if b.kind == "item"]
    assert items == [("First point", 0, False), ("nested point", 1, False), ("one", 0, True), ("two", 0, True)]
    bold = [r for r in blocks[1].runs if r.bold]
    assert bold and bold[0].text == "מודגש"
    assert any(r.href == "https://google.com" for r in blocks[1].runs)
    equation = next(b.plain for b in blocks if b.plain.startswith("Equation"))
    assert r"\( x_1 \, y \)" in equation and r"$$ \int_0^1 x^2 \, dx $$" in equation


@pytest.mark.parametrize(("text", "value", "fmt"), [
    ("1,200", 1200, "#,##0"), ("12.5", 12.5, None), ("45%", 0.45, "0%"), ("$12.50", 12.5, '"$"#,##0.00'),
    ("₪4,500", 4500.0, '"₪"#,##0.00'), ("=B2+B3", "=B2+B3", None), ("2026-12-01", dt.date(2026, 12, 1), "yyyy-mm-dd"),
    ("hello", "hello", None), ("", None, None),
])
def test_cells_get_real_values(text: str, value: object, fmt: str | None) -> None:
    assert documents.cell_value(text) == (value, fmt)


def test_a_word_file_with_hebrew_right_to_left(tmp_path: Path) -> None:
    from docx import Document

    out = documents.make(folder_with(tmp_path), "monthly-report.md", "docx")
    assert out.name == "monthly-report.docx" and not list(tmp_path.glob("*.part.*"))
    doc = Document(str(out))
    hebrew = next(p for p in doc.paragraphs if p.text.startswith("פסקה"))
    assert hebrew._p.pPr is not None and hebrew._p.pPr.find("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}bidi") is not None
    assert len(doc.tables) == 2 and doc.tables[0].cell(0, 0).text == "פריט"
    assert doc.core_properties.title == "דוח חודשי"


def test_an_excel_file_with_a_sheet_per_table(tmp_path: Path) -> None:
    from openpyxl import load_workbook

    out = documents.make(folder_with(tmp_path), "monthly-report.md", "xlsx")
    book = load_workbook(out)
    assert book.sheetnames == ["הוצאות", "Sales"]
    costs = book["הוצאות"]
    assert costs.sheet_view.rightToLeft and costs["B2"].value == 4500 and costs["C2"].value == 0.45
    assert costs["B3"].value == "=B2+B3" and costs.freeze_panes == "A2" and costs["A1"].font.bold
    assert book["Sales"]["B2"].value == 1200 and not book["Sales"].sheet_view.rightToLeft
    with pytest.raises(documents.FileError, match="no Markdown table"):
        documents.make(folder_with(tmp_path, "notes.md", "# Just text"), "notes.md", "xlsx")


def test_a_deck_with_titles_numbers_tables_and_notes(tmp_path: Path) -> None:
    from pptx import Presentation

    out = documents.make(folder_with(tmp_path), "monthly-report.md", "pptx")
    deck = Presentation(str(out))
    slides = list(deck.slides)
    assert [s.shapes.title.text_frame.text for s in slides] == ["דוח חודשי", "Summary", "הוצאות", "Sales"]
    assert slides[0].slide_layout == deck.slide_layouts[0]  # the title slide
    xml = slides[1].placeholders[1].text_frame._txBody.xml
    assert xml.count("buAutoNum") == 2  # "one" and "two" are numbered
    assert any(shape.has_table for shape in slides[2].shapes)
    assert slides[3].notes_slide.notes_text_frame.text == "say the numbers slowly."


def test_a_pdf_from_markdown_or_html(tmp_path: Path) -> None:
    printed: list[tuple[str, bool]] = []

    def printer(page: Path, out: Path, local_files: bool) -> None:
        printed.append((page.read_text(encoding="utf-8"), local_files))
        out.write_bytes(b"%PDF-1.7 " + b"x" * 1000)

    folder = folder_with(tmp_path)
    assert documents.make(folder, "monthly-report.md", "pdf", printer).read_bytes().startswith(b"%PDF")
    page, local = printed[0]
    assert local and 'e.dir = "auto"' in page and "renderMathInElement" in page and r"\int_0^1" in page
    (folder / "chart.html").write_text("<html><title>Chart</title></html>", encoding="utf-8")
    documents.make(folder, "chart.html", "pdf", printer)
    assert printed[1] == ("<html><title>Chart</title></html>", False)  # a designed page prints as it is

    def broken(page: Path, out: Path, local_files: bool) -> None:
        return None

    with pytest.raises(documents.FileError, match="did not print"):
        documents.make(folder, "chart.html", "pdf", broken)


def test_wrong_requests_are_refused(tmp_path: Path) -> None:
    folder = folder_with(tmp_path)
    for source, fmt, message in [("monthly-report.md", "odt", "format"), ("missing.md", "docx", "no artifact"),
                                 ("../secrets.md", "docx", "source must"), ("x.html", "docx", "only become a PDF"),
                                 ("monthly-report.docx", "pdf", "source must")]:
        with pytest.raises(documents.FileError, match=message):
            documents.make(folder, source, fmt)


def test_made_files_are_listed_but_only_downloaded(tmp_path: Path) -> None:
    folder = folder_with(tmp_path)
    documents.make(folder, "monthly-report.md", "docx")
    listed = {a.name: a.kind for a in artifacts.list_artifacts(folder)}
    assert listed == {"monthly-report.md": "markdown", "monthly-report.docx": "docx"}
    assert artifacts.read_artifact(folder, "monthly-report.docx") is None  # never shown as text
    assert artifacts.file_path(folder, "monthly-report.docx") == folder / "monthly-report.docx"
    assert artifacts.file_path(folder, "monthly-report.md") is None
    assert "make_file" in artifacts.instructions(folder, files=True)
    assert "make_file" not in artifacts.instructions(folder)


def test_the_routes(tmp_path: Path) -> None:
    folder = folder_with(tmp_path / "artifacts")
    queue = TaskQueue(EchoAgent(), ConversationStore())
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   queue, approval_store=ApprovalStore(), approval_secret=SECRET,
                                   artifacts_dir=folder))
    body = {"source": "monthly-report.md", "format": "xlsx"}
    assert client.post("/api/files/make", json=body, headers=AUTH).status_code == 401  # the tool's secret only
    made = client.post("/api/files/make", json=body, headers={"Authorization": f"Bearer {SECRET}"}).json()["text"]
    assert made.startswith("Made monthly-report.xlsx")
    refused = client.post("/api/files/make", json={"source": "nope.md", "format": "docx"},
                          headers={"Authorization": f"Bearer {SECRET}"}).json()["text"]
    assert refused.startswith("No file was made")
    assert client.get("/api/artifacts/monthly-report.xlsx/file").status_code == 401
    download = client.get("/api/artifacts/monthly-report.xlsx/file", headers=AUTH)
    assert download.status_code == 200 and download.content[:2] == b"PK"
    assert "monthly-report.xlsx" in download.headers["content-disposition"]
    assert client.get("/api/artifacts/monthly-report.md/file", headers=AUTH).status_code == 404
    assert client.get("/api/artifacts/monthly-report.xlsx", headers=AUTH).status_code == 404
    assert client.post("/api/artifacts/monthly-report.md/open", json={}, headers=AUTH).status_code == 404
    assert client.post("/api/artifacts/monthly-report.xlsx/open", json={}).status_code == 401


def test_a_made_file_is_sent_on_telegram(tmp_path: Path) -> None:
    folder = tmp_path / "artifacts"
    folder.mkdir()

    class Maker:
        def route(self, prompt: str, local: bool = False) -> str:
            return "sonnet"

        def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
            (folder / "plan.md").write_text("# Plan", encoding="utf-8")
            (folder / "plan.docx").write_bytes(b"PK fake docx")
            return RunResult("Here is the plan.", True, model=model)

        def review(self, prompt: str) -> RunResult:
            return RunResult("nothing", True)

    bot = FakeBot()
    documents_sent: list[bytes] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sendDocument"):
            documents_sent.append(request.content)
            return httpx.Response(200, json={"ok": True, "result": {}})
        return bot.handle(request)

    api = BotApi("123:abc", httpx.Client(transport=httpx.MockTransport(handle)))
    queue = TaskQueue(Maker(), ConversationStore(), artifacts_dir=folder)
    channel = TelegramChannel(api, ME, queue, tmp_path / "telegram.json", sleep=lambda s: None, background=False,
                              artifacts_dir=folder)
    bot.updates = [text_update(1, "make me a plan as a word file")]
    channel.poll_once()
    assert bot.sent() == ["Here is the plan.\n\nArtifacts (open them in the HUD): plan.md"]
    assert len(documents_sent) == 1 and b'filename="plan.docx"' in documents_sent[0] and b"PK fake docx" in \
        documents_sent[0]
    assert json.loads((tmp_path / "telegram.json").read_text(encoding="utf-8"))["offset"] == 2
