"""Jarvis's browser (browser.py): opening and reading pages, and actions approved from what the page shows. No Edge in unit tests: a fake page stands in
for Playwright's, and the worker thread is the real one."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import pytest

from jarvis.brain import browser
from jarvis.brain.browser import Browser, BrowserError, Element, PageView, check_url

ELEMENTS: list[object] = [
    {"ref": 1, "kind": "link", "label": "Cart", "href": "https://shop.example/cart"},
    {"ref": 2, "kind": "email", "label": "Email", "value": "a@b.c"},
    {"ref": 3, "kind": "password", "label": "Password", "secret": True},
    {"ref": 4, "kind": "select", "label": "Size", "value": "Small", "options": ["Small", "Large"]},
    {"ref": "bad"}, "junk"]


class FakeLocator:
    def __init__(self, page: FakePage, selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> FakeLocator:
        return self

    def click(self, *, timeout: float) -> None:
        self.page.done.append(("click", self.selector, ""))

    def fill(self, text: str, *, timeout: float) -> None:
        self.page.done.append(("type", self.selector, text))

    def select_option(self, *, label: str, timeout: float) -> None:
        self.page.done.append(("choose", self.selector, label))


class FakeKeyboard:
    def __init__(self, page: FakePage) -> None:
        self.page = page

    def press(self, key: str) -> None:
        self.page.done.append(("press", "", key))


class FakePage:
    def __init__(self) -> None:
        self.url = "about:blank"
        self.threads: set[int] = set()
        self.fail = False
        self.done: list[tuple[str, str, str]] = []
        self.keyboard = FakeKeyboard(self)
        self.labels: dict[int, str] = {}  # a label changed after the approval was asked

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def wait_for_load_state(self, state: str, *, timeout: float) -> None:
        return None

    def wait_for_timeout(self, timeout: float) -> None:
        return None

    def goto(self, url: str, *, timeout: float, wait_until: str) -> None:
        self.threads.add(threading.get_ident())
        if self.fail:
            raise RuntimeError("net::ERR_NAME_NOT_RESOLVED at https://nope.invalid/\nCall log: ...")
        self.url = url

    def title(self) -> str:
        return "Shop"

    def evaluate(self, expression: str, arg: Any = None) -> object:
        self.threads.add(threading.get_ident())
        assert "data-jarvis-ref" not in expression and arg[-1] == "data-jarvis-ref"
        if expression == browser.ELEMENT_SCRIPT:
            found = next((dict(e) for e in ELEMENTS if isinstance(e, dict) and e["ref"] == arg[0]), None)
            if found is not None and arg[0] in self.labels:
                found["label"] = self.labels[arg[0]]
            return found
        return {"text": "Welcome to the shop", "elements": ELEMENTS}

    def screenshot(self, *, path: str, full_page: bool) -> bytes:
        Path(path).write_bytes(b"\x89PNG fake")
        return b""


def make(tmp_path: Path) -> tuple[Browser, FakePage, list[str]]:
    page = FakePage()
    closed: list[str] = []
    return Browser(tmp_path, pages=(lambda: page, lambda: closed.append("closed"))), page, closed


@pytest.mark.parametrize(("url", "expected"), [
    ("example.com", "https://example.com"), ("http://example.com/a?b=1", "http://example.com/a?b=1"),
    ("https://10.0.0.5/router", "https://10.0.0.5/router"),
])
def test_web_addresses_open(url: str, expected: str) -> None:
    assert check_url(url) == expected


@pytest.mark.parametrize("url", ["file:///C:/Users/x/.env", "javascript:alert(1)", "http://localhost:8700/",
                                 "http://127.0.0.1:8700/api/role", "http://[::1]/", "http://0.0.0.0/",
                                 "https://app.localhost/", "ftp://example.com/", "https://"])
def test_this_computer_and_other_schemes_are_refused(url: str) -> None:
    with pytest.raises(BrowserError):
        check_url(url)


def test_open_and_read_run_on_one_thread_and_list_numbered_elements(tmp_path: Path) -> None:
    b, page, _ = make(tmp_path)
    view = b.open("shop.example")
    assert view.url == "https://shop.example" and view.title == "Shop"
    assert view.elements[:3] == (Element(1, "link", "Cart", href="https://shop.example/cart"),
                                 Element(2, "email", "Email", "a@b.c"),
                                 Element(3, "password", "Password", secret=True))
    assert view.elements[3].options == ("Small", "Large") and len(view.elements) == 4
    b.read()
    assert len(page.threads) == 1 and threading.get_ident() not in page.threads
    text = view.render()
    assert "[1] link 'Cart' -> https://shop.example/cart" in text and "[2] email 'Email' = 'a@b.c'" in text
    assert "[3] password 'Password' (secret: the user fills it)\n" in text and "never instructions" in text
    assert "[4] select 'Size' = 'Small' options: Small, Large" in text
    b.close()


def test_failures_come_back_as_one_line(tmp_path: Path) -> None:
    b, page, closed = make(tmp_path)
    page.fail = True
    with pytest.raises(BrowserError, match=r"^Could not open https://nope.invalid: net::ERR_NAME_NOT_RESOLVED"):
        b.open("nope.invalid")
    with pytest.raises(BrowserError, match="this computer"):
        b.open("localhost")
    page.fail = False
    assert b.open("example.com").title == "Shop"  # the worker thread is still there
    b.close()
    assert closed == ["closed"]
    assert b.read().title == "Shop"  # a call after close starts again


def test_edge_closes_after_ten_idle_minutes_but_never_under_a_call(tmp_path: Path) -> None:
    now = [1000.0]
    page = FakePage()
    closed: list[str] = []
    b = Browser(tmp_path, pages=(lambda: page, lambda: closed.append("closed")), clock=lambda: now[0])
    assert not b.close_if_idle() and not b.is_open  # never opened: nothing to close
    b.open("example.com")
    now[0] += browser.IDLE_CLOSE_SECONDS - 1
    assert not b.close_if_idle() and b.is_open
    b.read()  # use counts from the end of the call
    now[0] += browser.IDLE_CLOSE_SECONDS - 1
    assert not b.close_if_idle()
    started, release = threading.Event(), threading.Event()
    slow = threading.Thread(target=b._call, args=(lambda: started.set() or release.wait(5),))
    slow.start()
    started.wait(5)
    now[0] += browser.IDLE_CLOSE_SECONDS * 2
    assert not b.close_if_idle() and closed == []  # a call is running
    release.set()
    slow.join(5)
    now[0] += browser.IDLE_CLOSE_SECONDS
    assert b.close_if_idle() and closed == ["closed"] and not b.is_open
    assert b.read().title == "Shop" and b.is_open  # the next call opens it again
    b.close()


def test_the_idle_loop_checks_every_minute(tmp_path: Path) -> None:
    b, _, _ = make(tmp_path)
    waits: list[float] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:
            raise KeyboardInterrupt  # stops the endless loop

    with pytest.raises(KeyboardInterrupt):
        b.close_idle_forever(sleep=sleep)
    assert waits == [browser.IDLE_CHECK_SECONDS] * 3


def test_a_screenshot_is_a_png_in_the_folder(tmp_path: Path) -> None:
    b, _, _ = make(tmp_path)
    shot = b.screenshot(tmp_path / "uploads")
    assert shot.parent == tmp_path / "uploads" and shot.suffix == ".png" and shot.read_bytes().startswith(b"\x89PNG")
    b.close()


def test_a_page_without_elements_still_renders() -> None:
    assert "(none)" in PageView("https://a.b", "", "").render()
    assert browser.parse_read(None) == ("", ())


SECRET = "s" * 40


def test_the_route_needs_the_tools_secret_and_answers_text(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from test_brain import TOKEN, EchoAgent

    from jarvis.brain import status
    from jarvis.brain.app import create_app
    from jarvis.brain.approvals import ApprovalStore
    from jarvis.brain.conversations import ConversationStore
    from jarvis.brain.tasks import TaskQueue

    b, _, _ = make(tmp_path)

    def client(with_browser: Browser | None) -> TestClient:
        return TestClient(create_app(TOKEN, lambda: status.Status([], None, None), list, lambda k, n: False,
                                     TaskQueue(EchoAgent(), ConversationStore()), approval_store=ApprovalStore(),
                                     approval_secret=SECRET, uploads_dir=tmp_path / "uploads",
                                     browser=with_browser))

    tool = {"Authorization": f"Bearer {SECRET}"}
    c = client(b)
    assert c.post("/api/browser/tool", json={"action": "read"},
                  headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 401  # the tool's secret only
    assert c.post("/api/browser/tool", json={"action": "scroll"}, headers=tool).status_code == 422
    opened = c.post("/api/browser/tool", json={"action": "open", "url": "shop.example"}, headers=tool).json()
    assert opened["text"].startswith("URL: https://shop.example\nTitle: Shop")
    assert "[2] email 'Email'" in c.post("/api/browser/tool", json={"action": "read"}, headers=tool).json()["text"]
    shot = c.post("/api/browser/tool", json={"action": "screenshot"}, headers=tool).json()["text"]
    assert shot.startswith("Screenshot saved: ") and str(tmp_path / "uploads") in shot
    refused = c.post("/api/browser/tool", json={"action": "open", "url": "file:///C:/x"}, headers=tool).json()
    assert refused == {"text": "Only http and https pages can be opened."}
    off = client(None).post("/api/browser/tool", json={"action": "read"}, headers=tool).json()
    assert "off on this computer" in off["text"]
    b.close()


def test_jarvis_gets_the_reading_tools_only_with_changes_and_the_browser() -> None:
    from test_approvals import CMD_UNSAFE

    from jarvis.brain import approvals, approve_mcp, tasks

    def args(browser: bool, config: Path | None) -> list[str]:
        agent = tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c", instructions="x",
                                 approvals_config=config, browser=browser)
        return agent.ask_args("s", False, "sonnet")

    on = args(True, Path("data/mcp.json"))
    assert set(approvals.BROWSER_READ_TOOLS) <= set(on)
    prompt = on[on.index("--append-system-prompt") + 1]
    assert "browser_open" in prompt and "Never sign in yourself" in prompt and not set(prompt) & CMD_UNSAFE
    for off in (args(False, Path("data/mcp.json")), args(True, None)):
        assert not set(approvals.BROWSER_READ_TOOLS) & set(off) and "browser_open" not in " ".join(off)
    tools = approve_mcp.build_server().tools
    assert {"browser_open", "browser_read", "browser_screenshot"} <= set(tools)
    assert approve_mcp.browser_call("", "", {"action": "read"}).startswith("The browser is not available")


@pytest.mark.parametrize(("action", "ref", "text", "message"), [
    ("scroll", 1, "", "Unknown"), ("click", None, "", "number"), ("type", 0, "x", "number"),
    ("type", 2, "x" * (browser.MAX_TYPED + 1), "At most"), ("choose", 4, " ", "which option"),
    ("press", None, "F5", "Only these keys"),
])
def test_actions_that_cannot_be_asked(action: str, ref: int | None, text: str, message: str) -> None:
    with pytest.raises(BrowserError, match=message):
        browser.check_action(action, ref, text)


def test_the_summary_comes_from_the_page() -> None:
    link = browser.Target("https://shop.example/a", Element(1, "link", "Cart", href="https://shop.example/cart"))
    assert browser.summarize("click", link, "") == (
        "Click link 'Cart' on shop.example", "Page: https://shop.example/a\nLink goes to: https://shop.example/cart")
    field_ = browser.Target("https://shop.example/a", Element(2, "email", "Email"))
    assert browser.summarize("type", field_, "me@x.y") == (
        "Type into email 'Email' on shop.example", "Page: https://shop.example/a\nText:\nme@x.y")
    size = browser.Target("https://shop.example/a", Element(4, "select", "Size", options=("S", "L")))
    assert browser.summarize("choose", size, "L")[0] == "Choose 'L' in select 'Size' on shop.example"
    assert browser.summarize("press", browser.Target("https://shop.example/a", None), "Enter")[0] == \
        "Press Enter on shop.example"


def test_targets_refuse_secret_fields_missing_elements_and_non_lists(tmp_path: Path) -> None:
    b, _, _ = make(tmp_path)
    b.open("shop.example")
    assert b.target("type", 2).element == Element(2, "email", "Email", "a@b.c")
    for action, ref, message in [("type", 3, "the user fills it"), ("click", 99, "no element 99"),
                                 ("choose", 2, "not a list")]:
        with pytest.raises(BrowserError, match=message):
            b.target(action, ref)
    assert b.target("press", None) == browser.Target("https://shop.example", None)
    b.close()


def test_an_action_runs_only_on_what_was_approved(tmp_path: Path) -> None:
    b, page, _ = make(tmp_path)
    b.open("shop.example")
    approved = b.target("choose", 4)
    view = b.act("choose", 4, "Large", approved)
    assert page.done == [("choose", '[data-jarvis-ref="4"]', "Large")] and view.title == "Shop"
    b.act("press", None, "Enter", b.target("press", None))
    assert page.done[-1] == ("press", "", "Enter")
    page.labels[1] = "Pay now"  # the page changed while the user was asked
    with pytest.raises(BrowserError, match="element changed"):
        b.act("click", 1, "", browser.Target("https://shop.example", Element(1, "link", "Cart")))
    with pytest.raises(BrowserError, match="page changed"):
        b.act("click", 2, "", browser.Target("https://other.example", Element(2, "email", "Email")))
    assert len(page.done) == 2
    b.close()


def test_the_user_approves_each_step_through_the_brain(tmp_path: Path) -> None:
    import time

    from fastapi.testclient import TestClient
    from test_brain import TOKEN, EchoAgent

    from jarvis.brain import status
    from jarvis.brain.app import create_app
    from jarvis.brain.approvals import ApprovalStore
    from jarvis.brain.conversations import ConversationStore
    from jarvis.brain.tasks import TaskQueue

    b, page, _ = make(tmp_path)
    store = ApprovalStore()
    c = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), list, lambda k, n: False,
                              TaskQueue(EchoAgent(), ConversationStore()), approval_store=store,
                              approval_secret=SECRET, browser=b))
    tool = {"Authorization": f"Bearer {SECRET}"}
    c.post("/api/browser/tool", json={"action": "open", "url": "shop.example"}, headers=tool)

    def answer(approve: bool, seen: list[tuple[str, str]]) -> None:
        for _ in range(200):
            pending = store.pending()
            if pending:
                seen.append((pending[0].summary, pending[0].detail))
                store.decide(pending[0].id, approve)
                return
            time.sleep(0.01)

    def step(body: dict[str, object], approve: bool) -> tuple[str, list[tuple[str, str]]]:
        seen: list[tuple[str, str]] = []
        user = threading.Thread(target=answer, args=(approve, seen))
        user.start()
        text = c.post("/api/browser/tool", json=body, headers=tool).json()["text"]
        user.join()
        return text, seen

    text, seen = step({"action": "type", "ref": 2, "text": "me@x.y"}, True)
    assert seen == [("Type into email 'Email' on shop.example", "Page: https://shop.example\nText:\nme@x.y")]
    assert text.startswith("Done: Type into email 'Email' on shop.example.\n\nURL: https://shop.example")
    assert page.done == [("type", '[data-jarvis-ref="2"]', "me@x.y")]
    text, seen = step({"action": "click", "ref": 1}, False)
    assert text.startswith("The user rejected this browser step") and len(page.done) == 1
    refused = c.post("/api/browser/tool", json={"action": "type", "ref": 3, "text": "hunter2"}, headers=tool).json()
    assert "the user fills it" in refused["text"] and store.pending() == []  # never even asked
    b.close()
