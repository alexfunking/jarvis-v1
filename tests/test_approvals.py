"""Approvals: every change Jarvis wants to make waits for the user, and anything unclear is a deny."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent

from jarvis.brain import approvals, status, tasks
from jarvis.brain.app import create_app
from jarvis.brain.approve_mcp import forward, write_config
from jarvis.brain.config import Settings
from jarvis.brain.conversations import ConversationStore

AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "s" * 40
ASK = {"Authorization": f"Bearer {SECRET}"}
CMD_UNSAFE = set('"&|<>^%!')


def test_describe_shows_what_will_change() -> None:
    assert approvals.describe("Bash", {"command": "git switch -c fix", "description": "New branch"}) == (
        "Run a command: New branch", "git switch -c fix")
    summary, detail = approvals.describe("Edit", {"file_path": r"C:\Vault\a.md", "old_string": "x",
                                                  "new_string": "y", "replace_all": True})
    assert summary == r"Edit C:\Vault\a.md (every occurrence)" and "Replace:\nx" in detail and "With:\ny" in detail
    assert approvals.describe("Write", {"file_path": "n.md", "content": "שלום"}) == ("Write n.md", "שלום")
    assert approvals.describe("Write", {"file_path": "n.md", "content": "a" * 9000})[1].endswith("…")
    assert approvals.describe("WebFetch", {"url": "https://x.test"})[0] == "Use WebFetch"


def _answer_later(store: approvals.ApprovalStore, approve: bool) -> threading.Thread:
    def answer() -> None:
        for _ in range(200):
            waiting = store.pending()
            if waiting:
                store.decide(waiting[0].id, approve)
                return
            time.sleep(0.01)

    thread = threading.Thread(target=answer)
    thread.start()
    return thread


def test_ask_waits_for_the_user() -> None:
    store = approvals.ApprovalStore()
    thread = _answer_later(store, True)
    assert store.ask("Write", {"file_path": "n.md", "content": "hi"}) == {
        "behavior": "allow", "updatedInput": {"file_path": "n.md", "content": "hi"}}
    thread.join()
    thread = _answer_later(store, False)
    answer = store.ask("Bash", {"command": "rm -rf x"})
    thread.join()
    assert answer["behavior"] == "deny" and "rejected" in str(answer["message"])
    assert store.pending() == []


def test_an_unanswered_approval_expires_as_a_deny() -> None:
    store = approvals.ApprovalStore(timeout=0.05)
    answer = store.ask("Bash", {"command": "mkdir x"})
    assert answer["behavior"] == "deny" and "in time" in str(answer["message"])
    late = store.open("Bash", {"command": "mkdir y"})
    time.sleep(0.06)
    assert store.decide(late.id, True).state == approvals.EXPIRED  # type: ignore[union-attr]


def test_an_answer_is_final() -> None:
    store = approvals.ApprovalStore()
    item = store.open("Bash", {"command": "mkdir x"})
    assert store.decide(item.id, False).state == approvals.REJECTED  # type: ignore[union-attr]
    assert store.decide(item.id, True).state == approvals.REJECTED  # type: ignore[union-attr]
    assert store.decide("nope", True) is None


def _client(store: approvals.ApprovalStore | None) -> TestClient:
    app = create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                     tasks.TaskQueue(EchoAgent(), ConversationStore()),
                     approval_store=store, approval_secret=SECRET if store else "")
    return TestClient(app)


def test_the_api_flow_and_its_two_keys() -> None:
    store = approvals.ApprovalStore()
    client = _client(store)
    body = {"tool_name": "Write", "input": {"file_path": "n.md", "content": "hi"}}
    assert client.post("/api/approvals/ask", json=body, headers=AUTH).status_code == 401  # the user's token: no
    assert client.get("/api/approvals", headers=ASK).status_code == 401  # the approval secret: no
    result: dict[str, object] = {}

    def ask() -> None:
        result.update(client.post("/api/approvals/ask", json=body, headers=ASK).json())

    thread = threading.Thread(target=ask)
    thread.start()
    for _ in range(200):
        waiting = client.get("/api/approvals", headers=AUTH).json()
        if waiting:
            break
        time.sleep(0.01)
    assert waiting[0]["summary"] == "Write n.md" and waiting[0]["state"] == "pending"
    answered = client.post(f"/api/approvals/{waiting[0]['id']}", json={"approve": True}, headers=AUTH)
    assert answered.json()["state"] == "approved"
    thread.join()
    assert result == {"behavior": "allow", "updatedInput": {"file_path": "n.md", "content": "hi"}}
    assert client.post("/api/approvals/nope", json={"approve": True}, headers=AUTH).status_code == 404


def test_without_a_store_nothing_can_be_approved() -> None:
    client = _client(None)
    assert client.get("/api/approvals", headers=AUTH).json() == []
    body = {"tool_name": "Write", "input": {}}
    assert client.post("/api/approvals/ask", json=body, headers={"Authorization": "Bearer "}).status_code == 401
    assert client.post("/api/approvals/x", json={"approve": True}, headers=AUTH).status_code == 404


def test_the_tool_forwards_and_denies_when_in_doubt() -> None:
    def brain(reply: httpx.Response) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(lambda request: reply))

    allowed = {"behavior": "allow", "updatedInput": {"command": "ls"}}
    assert forward("http://b/ask", SECRET, "Bash", {"command": "ls"},
                   brain(httpx.Response(200, json=allowed))) == allowed
    for reply in (httpx.Response(401, json={"detail": "no"}), httpx.Response(200, text="oops"),
                  httpx.Response(200, json={"behavior": "maybe"})):
        assert forward("http://b/ask", SECRET, "Bash", {}, brain(reply))["behavior"] == "deny"

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    assert forward("http://b/ask", SECRET, "Bash", {}, httpx.Client(transport=httpx.MockTransport(down)))[
        "behavior"] == "deny"
    assert forward("", "", "Bash", {})["behavior"] == "deny"


def test_the_mcp_config_starts_this_server(tmp_path: Path) -> None:
    path = write_config(tmp_path / "mcp.json", "http://127.0.0.1:8700/api/approvals/ask", SECRET, "py.exe")
    server = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["jarvis"]
    assert server["command"] == "py.exe" and server["args"] == ["-m", "jarvis.brain.approve_mcp"]
    assert server["env"]["JARVIS_APPROVAL_SECRET"] == SECRET
    assert approvals.PROMPT_TOOL == "mcp__jarvis__approve"


def test_changes_route_every_prompt_to_the_approval_tool() -> None:
    agent = tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c", instructions="x",
                             approvals_config=Path("data/mcp.json"))
    args = agent.ask_args("s", False, "haiku")
    assert args[args.index("--permission-mode") + 1] == "default"
    assert args[args.index("--tools") + 1] == tasks.CHANGE_TOOLS
    assert args[args.index("--mcp-config") + 1] == str(Path("data/mcp.json")) and "--strict-mcp-config" in args
    assert args[args.index("--permission-prompt-tool") + 1] == "mcp__jarvis__approve"
    assert args[args.index("--allowedTools") + 1] == "Edit(02_Projects/Jarvis/Memory/**)"  # memory: no approval
    assert not set("".join(args)) & CMD_UNSAFE
    review = agent._args(tasks.REVIEW_MODEL, ["--no-session-persistence"])  # the memory review never asks
    assert review[review.index("--permission-mode") + 1] == "dontAsk" and "--mcp-config" not in review


def test_the_instructions_say_changes_wait_for_approval() -> None:
    text = tasks.system_prompt(Path(r"C:\Vault"), Path(r"C:\Projects"), changes=True)
    assert "approves" in text and "never push" in text and not set(text) & CMD_UNSAFE
    assert "You cannot run commands" in tasks.system_prompt(Path(r"C:\Vault"), Path(r"C:\Projects"))


def test_changes_are_on_for_the_desktop_only(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(f"JARVIS_TOKEN={TOKEN}\n", encoding="utf-8")
    assert Settings.load(env, {}).changes
    assert not Settings.load(env, {"JARVIS_CHANGES": "0"}).changes
    backup = {"JARVIS_ROLE": "backup", "JARVIS_PRIMARY_URL": "http://100.1.2.3:8700"}
    assert not Settings.load(env, backup).changes
