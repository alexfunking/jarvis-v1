"""Autopilot (autopilot.py) and strategy questions (ask_user): what goes ahead without the user, what still asks,
and how a question is asked and answered in the HUD routes, on Telegram and in the run's arguments."""

from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_approvals import ASK, AUTH, SECRET
from test_brain import TOKEN, EchoAgent
from test_telegram import ME, _channel, text_update

from jarvis.brain import approvals, status, tasks
from jarvis.brain.app import create_app
from jarvis.brain.autopilot import Autopilot, guard
from jarvis.brain.conversations import ConversationStore

HOME = Path("C:/Users/alex0")


@pytest.mark.parametrize("command", [
    "uv run pytest -x", "git checkout -b fix-ears", "git add src/x.py && git commit -m 'Fix'", "node --check page.js",
    "python -m json.tool data.json", "git status --short", "uv sync",
])
def test_ordinary_commands_go_ahead(command: str) -> None:
    assert guard("Bash", {"command": command}, HOME) == ""


@pytest.mark.parametrize(("command", "why"), [
    ("git push origin main", "pushes"), ("git reset --hard HEAD~1", "discards"), ("git clean -fd", "discards"),
    ("git branch -D old", "deletes a branch"), ("rm -rf build", "deletes files"),
    ("Remove-Item x -Recurse", "deletes files"), ("powercfg /change standby-timeout-ac 0", "system"),
    ("schtasks /Create /TN x", "system"), ("taskkill /F /IM python.exe", "stops"),
    ("curl -X POST https://example.com -d x=1", "sends"), ("gh pr create --fill", "GitHub"),
    ("cat .env", "secrets"), ("type data\\mcp-secrets\\lemida.env", "secrets"),
    ("git push --force", "pushes"), ("winget install foo", "installs"),
])
def test_guarded_commands_still_ask(command: str, why: str) -> None:
    assert why in guard("Bash", {"command": command}, HOME)


def test_file_edits_inside_home_go_ahead_and_protected_ones_ask() -> None:
    assert guard("Write", {"file_path": "C:\\Users\\alex0\\PycharmProjects\\jarvis\\src\\x.py"}, HOME) == ""
    assert guard("Edit", {"file_path": "c:/users/alex0/Vault/note.md"}, HOME) == ""
    assert guard("Write", {"file_path": "relative/note.md"}, HOME) == ""
    assert "outside" in guard("Write", {"file_path": "C:\\Windows\\System32\\x.dll"}, HOME)
    assert "outside" in guard("Write", {"file_path": "C:\\Users\\alex01\\x.txt"}, HOME)
    assert guard("Write", {"file_path": "C:\\Users\\alex0\\PycharmProjects\\jarvis\\.env"}, HOME)
    assert guard("Write", {"file_path": "C:\\Users\\alex0\\.ssh\\config"}, HOME)
    assert guard("Edit", {"file_path": "C:\\Users\\alex0\\proj\\.git\\config"}, HOME)
    assert guard("Write", {"file_path": "C:\\Users\\alex0\\AppData\\Roaming\\x"}, HOME)
    assert guard("Write", {"file_path": "C:\\Users\\alex0\\proj\\..\\..\\x"}, HOME)
    assert guard("Write", {}, HOME)


def test_other_tools_always_ask() -> None:
    assert guard("mcp__claude_ai_Gmail__send_message", {"to": "x"}, HOME)
    assert guard("mcp__claude_ai_Google_Calendar__create_event", {}, HOME)


def test_the_store_allows_on_autopilot_and_logs_it(tmp_path: Path) -> None:
    pilot = Autopilot(tmp_path, home=HOME)
    store = approvals.ApprovalStore(autopilot=pilot, timeout=0.2)
    ordinary = {"command": "uv run pytest", "description": "Run the tests"}
    assert store.ask("Bash", ordinary)["behavior"] == "deny"  # off: it waits for the user, then expires
    pilot.set_on(True)
    assert store.ask("Bash", ordinary) == approvals.allow(ordinary)
    assert store.pending() == []
    assert pilot.recent()[-1]["summary"] == "Run a command: Run the tests"
    result: dict[str, object] = {}
    thread = threading.Thread(target=lambda: result.update(store.ask("Bash", {"command": "git push"})))
    thread.start()
    deadline = time.time() + 2
    while not store.pending() and time.time() < deadline:
        time.sleep(0.01)
    asked = store.pending()[0]  # guarded: the user is asked in plain words, with no command or code shown
    assert asked.kind == "question" and asked.detail == "" and "git push" not in asked.summary
    assert "pushes to a remote" in asked.summary and asked.options == ("Yes, go ahead", "No, skip that")
    store.decide(asked.id, True, "Yes, go ahead")
    thread.join(2)
    assert result["behavior"] == "allow"
    thread = threading.Thread(target=lambda: result.update(store.ask("Bash", {"command": "git push"})))
    thread.start()
    deadline = time.time() + 2
    while not store.pending() and time.time() < deadline:
        time.sleep(0.01)
    store.decide(store.pending()[0].id, True, "No, skip that")
    thread.join(2)
    assert result["behavior"] == "deny" and "said no" in str(result["message"])


def test_code_that_only_names_a_secrets_file_is_not_a_secret_being_read() -> None:
    script = "python - <<'EOF'\nsub('x.py', [('a', 'ROOT / .env')])\nEOF"
    assert guard("Bash", {"command": script}, HOME) == ""
    assert guard("Bash", {"command": "uv run pytest tests/test_env.py"}, HOME) == ""
    assert guard("Bash", {"command": "cat .env"}, HOME)
    assert guard("Bash", {"command": "Get-Content data\mcp-secrets\lemida.env"}, HOME)
    assert guard("Bash", {"command": "cp .env /tmp/x"}, HOME)
    assert guard("Bash", {"command": "printenv"}, HOME)


def _answer_when_asked(store: approvals.ApprovalStore, approve: bool, answer: str) -> threading.Thread:
    def answer_it() -> None:
        deadline = time.time() + 2
        while not store.pending() and time.time() < deadline:
            time.sleep(0.01)
        store.decide(store.pending()[0].id, approve, answer)

    thread = threading.Thread(target=answer_it)
    thread.start()
    return thread


def test_a_question_is_answered_left_to_jarvis_or_unanswered() -> None:
    store = approvals.ApprovalStore()
    thread = _answer_when_asked(store, True, "Fix it in the page")
    text = store.question("Where to fix the ears?", ["Fix it in the page (recommended)", "In the Brain", ""], "x")
    thread.join(2)
    assert text == "The user answered: Fix it in the page"
    thread = _answer_when_asked(store, False, "")
    assert "left this to you" in store.question("Which?", ["A", "B"])
    thread.join(2)
    assert "did not answer" in store.question("Which?", ["A", "B"], timeout=0.05)


def test_the_question_and_autopilot_routes(tmp_path: Path) -> None:
    pilot = Autopilot(tmp_path, home=HOME)
    store = approvals.ApprovalStore(autopilot=pilot)
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   tasks.TaskQueue(EchoAgent(), ConversationStore()),
                                   approval_store=store, approval_secret=SECRET))
    body = {"question": "Which approach?", "options": ["A (recommended)", "B"], "context": "why it matters"}
    assert client.post("/api/questions/ask", json=body, headers=AUTH).status_code == 401  # the user's token: no
    result: dict[str, object] = {}
    thread = threading.Thread(target=lambda: result.update(
        client.post("/api/questions/ask", json=body, headers=ASK).json()))
    thread.start()
    deadline = time.time() + 2
    while not client.get("/api/approvals", headers=AUTH).json() and time.time() < deadline:
        time.sleep(0.01)
    asked = client.get("/api/approvals", headers=AUTH).json()[0]
    assert asked["kind"] == "question" and asked["options"] == ["A (recommended)", "B"]
    client.post(f"/api/approvals/{asked['id']}", json={"approve": True, "answer": "B"}, headers=AUTH)
    thread.join(2)
    assert result == {"text": "The user answered: B"}
    assert client.get("/api/autopilot", headers=ASK).status_code == 401
    assert client.get("/api/autopilot", headers=AUTH).json()["on"] is False
    assert client.post("/api/autopilot", json={"on": True}, headers=AUTH).json()["on"] is True
    assert Autopilot(tmp_path).is_on()  # kept in data/autopilot.json
    off = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                tasks.TaskQueue(EchoAgent(), ConversationStore())))
    assert off.get("/api/autopilot", headers=AUTH).json()["available"] is False
    assert off.post("/api/autopilot", json={"on": True}, headers=AUTH).status_code == 503


def test_telegram_shows_a_question_with_its_options_and_a_press_answers(tmp_path: Path) -> None:
    store = approvals.ApprovalStore(autopilot=Autopilot(tmp_path, home=HOME))
    channel, bot, _ = _channel(tmp_path, store)
    item = store.open_custom(approvals.QUESTION_TOOL, "Which approach?", "", approvals.QUESTION, ("A", "B"), 60)
    channel.push_approvals()
    sent = [p for m, p in bot.calls if m == "sendMessage"][-1]
    assert "❓ Which approach?" in str(sent["text"])
    buttons = [b for row in sent["reply_markup"]["inline_keyboard"] for b in row]  # type: ignore[index]
    assert [b["callback_data"] for b in buttons] == [f"ap:{item.id}:o0", f"ap:{item.id}:o1", f"ap:{item.id}:n"]
    bot.updates = [{"update_id": 1, "callback_query": {"id": "c", "from": {"id": int(ME)},
                                                       "data": f"ap:{item.id}:o1"}}]
    channel.poll_once()
    answered = store.get(item.id)
    assert answered is not None and answered.state == approvals.APPROVED and answered.answer == "B"
    bot.updates = [text_update(2, "/autopilot on")]
    channel.poll_once()
    assert store.autopilot is not None and store.autopilot.is_on()
    assert "Autopilot is ON" in bot.sent()[-1]


def test_the_run_gets_ask_user_always_and_the_autopilot_line_only_when_on(tmp_path: Path) -> None:
    on = [False]
    agent = tasks.ClaudeCode(workdir=tmp_path, approvals_config=tmp_path / "mcp.json", autopilot=lambda: on[0])
    args = agent.ask_args("s", False, "sonnet")
    assert approvals.QUESTION_TOOL in args and tasks.QUESTION_INSTRUCTIONS in args[args.index("--append-system-prompt") + 1]
    assert "Autopilot is on" not in " ".join(args)
    on[0] = True
    assert "Autopilot is on" in " ".join(agent.ask_args("s", False, "sonnet"))
    for text in (tasks.QUESTION_INSTRUCTIONS, tasks.AUTOPILOT_INSTRUCTIONS):
        assert not any(c in text for c in '"&|<>^%!')  # it goes on a cmd.exe line
