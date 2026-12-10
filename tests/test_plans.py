"""The plans: claude.ai connectors (Gmail, Calendar, Claude Docs for the training plan, Spotify) and live pages
(the study plan: a page in the repo whose data is a vault JSON file that Jarvis and the page both update)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent

from jarvis.brain import app as app_mod
from jarvis.brain import artifacts, connectors, status, tasks
from jarvis.brain.conversations import ConversationStore

AUTH = {"Authorization": f"Bearer {TOKEN}"}
SOURCE = "01_University/Study Plan.json"
PAGE = ('<!doctype html><title>Study plan</title><body><div id="app"></div>'
        f'<script type="application/json" id="jarvis-data" data-source="{SOURCE}"></script>'
        '<script>var s=JSON.parse(document.getElementById("jarvis-data").textContent);</script></body>')


# ---- connectors ------------------------------------------------------------------------------------------------------
def _agent(**kwargs: object) -> tasks.ClaudeCode:
    return tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c", instructions="x",
                            **kwargs)  # type: ignore[arg-type]


def test_with_connectors_reads_are_free_and_everything_else_asks(tmp_path: Path) -> None:
    agent = _agent(connectors=True, approvals_config=tmp_path / "mcp.json")
    args = agent.ask_args("s", False, "sonnet")
    assert "--strict-mcp-config" not in args  # it would drop the claude.ai connectors
    tools = args[args.index("--tools") + 1]
    assert "ToolSearch" in tools
    for tool in ("mcp__claude_ai_Gmail__search_threads", "mcp__claude_ai_Google_Calendar__list_events",
                 "mcp__claude_ai_Claude_Docs__read"):
        assert tool in args
    for tool in ("mcp__claude_ai_Gmail__send_message", "mcp__claude_ai_Google_Calendar__create_event",
                 "mcp__claude_ai_Claude_Docs__update", "mcp__claude_ai_Claude_Docs__export"):
        assert tool not in args  # a permission prompt each time
    assert "Connected services" in args[args.index("--append-system-prompt") + 1]
    review = agent._args("sonnet", ["--no-session-persistence"])
    assert "mcp__claude_ai_Gmail__search_threads" not in review  # the memory review never gets them


def test_connectors_run_on_the_cli_sign_in_not_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    # The test must not depend on this shell: a flag left in the environment (the Brain's own, say) would show up.
    monkeypatch.delenv(connectors.ENV_FLAG, raising=False)
    seen: dict[str, str] = {}

    line = b'{"type":"result","result":"ok","is_error":false,"total_cost_usd":0}\n'

    class Out:
        def __iter__(self) -> Iterator[bytes]:
            return iter([line])

        def read(self) -> bytes:
            return line

    class Proc:
        stdin = None
        stdout = Out()
        pid = 1

        def __init__(self, args: list[str], **kw: object) -> None:
            env = kw["env"]
            assert isinstance(env, dict)
            seen.update({k: env.get(k, "") for k in (connectors.TOKEN_VAR, connectors.ENV_FLAG)})

        def wait(self) -> int:
            return 0

        def poll(self) -> int:
            return 0

    import subprocess
    original = subprocess.Popen
    subprocess.Popen = Proc  # type: ignore[misc,assignment]
    try:
        result = _agent(connectors=True, oauth_token="tok")._run(["x"], "hi", 5, stream=True, connectors=True)
        assert result.ok and seen == {connectors.TOKEN_VAR: "", connectors.ENV_FLAG: "true"}
        _agent(oauth_token="tok")._run(["x"], "hi", 5)
        assert seen == {connectors.TOKEN_VAR: "tok", connectors.ENV_FLAG: ""}
    finally:
        subprocess.Popen = original  # type: ignore[misc]


# ---- live pages ------------------------------------------------------------------------------------------------------
def _vault(tmp_path: Path, data: object) -> Path:
    vault = tmp_path / "vault"
    (vault / "01_University").mkdir(parents=True)
    (vault / SOURCE).write_text(json.dumps(data), encoding="utf-8")
    return vault


def test_a_live_page_gets_its_vault_data_and_saves_only_there(tmp_path: Path) -> None:
    vault = _vault(tmp_path, {"items": [{"id": "a", "title": "</script><b>x", "done": False}]})
    filled = artifacts.with_data(PAGE, vault)
    assert '"id": "a"' in filled and "</script><b>" not in filled  # escaped: the tag cannot close early
    path = artifacts.save_data(PAGE, vault, {"items": [{"id": "a", "done": True}]})
    assert json.loads(path.read_text(encoding="utf-8"))["items"][0]["done"] is True
    assert f'data-source="{SOURCE}"></script>' in artifacts.with_data(PAGE, None)  # no vault: left empty


def test_a_page_cannot_point_outside_the_vault(tmp_path: Path) -> None:
    vault = _vault(tmp_path, {})
    for source in ("../secrets.json", "C:/Users/x/a.json", "notes.md", "a/../../b.json"):
        page = PAGE.replace(SOURCE, source)
        try:
            artifacts.save_data(page, vault, {"x": 1})
        except ValueError:
            continue
        raise AssertionError(f"saved through {source}")


def test_live_pages_are_listed_with_their_data_and_jarvis_may_edit_that_file(tmp_path: Path) -> None:
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "study-plan.html").write_text(PAGE, encoding="utf-8")
    (pages / "plain.html").write_text("<title>x</title>", encoding="utf-8")
    live = artifacts.live_pages(pages)
    assert live == [artifacts.LivePage("study-plan.html", "Study plan", SOURCE)]
    agent = _agent(live=tuple(live))
    args = agent.ask_args("s", False, "sonnet")
    assert f"Edit({SOURCE})" in args
    assert "Live pages: Study plan shows the vault file" in args[args.index("--append-system-prompt") + 1]
    read_only = _agent(live=tuple(live), memory_writable=False)
    assert f"Edit({SOURCE})" not in read_only.ask_args("s", False, "sonnet")


def test_the_hud_opens_a_live_page_and_saves_a_tick(tmp_path: Path, monkeypatch: object) -> None:
    vault = _vault(tmp_path, {"items": [{"id": "a", "done": False}]})
    pages, own = tmp_path / "pages", tmp_path / "own"
    pages.mkdir()
    own.mkdir()
    (pages / "study-plan.html").write_text(PAGE, encoding="utf-8")
    original = app_mod.PAGES_DIR
    app_mod.PAGES_DIR = pages
    try:
        client = TestClient(app_mod.create_app(TOKEN, lambda: status.Status([], None, None), lambda: [],
                                               lambda k, n: False, tasks.TaskQueue(EchoAgent(), ConversationStore()),
                                               artifacts_dir=own, vault_dir=vault))
        assert [a["name"] for a in client.get("/api/artifacts", headers=AUTH).json()] == ["study-plan.html"]
        page = client.get("/api/artifacts/study-plan.html", headers=AUTH).json()
        assert page["live"] is True and '"done": false' in page["content"]
        saved = client.put("/api/artifacts/study-plan.html/data", json={"data": {"items": [{"id": "a", "done": True}]}},
                           headers=AUTH)
        assert saved.json() == {"saved": True}
        assert json.loads((vault / SOURCE).read_text(encoding="utf-8"))["items"][0]["done"] is True
        assert client.put("/api/artifacts/nope.html/data", json={"data": {}}, headers=AUTH).status_code == 404
    finally:
        app_mod.PAGES_DIR = original


def test_the_study_plan_page_in_the_repo_is_live_and_needs_no_claude_ai() -> None:
    page = (Path(app_mod.__file__).resolve().parents[3] / "web" / "pages" / "study-plan.html").read_text(
        encoding="utf-8")
    assert artifacts.data_source(page) == "01_University/Study Plan - Semester A.json"
    assert "jarvis:save-data" in page and "window.claude" not in page and "localStorage" not in page


def test_saved_tool_results_of_his_own_sessions_are_readable(tmp_path: Path) -> None:
    folder = connectors.results_folder(Path(r"C:\Users\me\Vault"), home=tmp_path)
    assert folder == tmp_path / ".claude" / "projects" / "C--Users-me-Vault"
    agent = _agent(connectors=True, approvals_config=tmp_path / "mcp.json")
    args = agent.ask_args("s", False, "sonnet")
    assert any(a.startswith("Read(//") and a.endswith("/**)") and ".claude/projects/" in a for a in args)
    assert "open it with Read" in args[args.index("--append-system-prompt") + 1]
