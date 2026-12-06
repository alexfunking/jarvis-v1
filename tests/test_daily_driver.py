"""Daily-driver steps: chats in parallel and STOP, answers streamed as they are written, files attached, and a
working folder per chat with trusted mode."""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent
from test_telegram import ME, FakeBot, text_update

from jarvis.brain import status, tasks, uploads, workspace
from jarvis.brain.app import create_app, usage_check
from jarvis.brain.conversations import ConversationStore
from jarvis.brain.tasks import RunResult, TaskQueue
from jarvis.brain.telegram_channel import BotApi, TelegramChannel, progress_text

AUTH = {"Authorization": f"Bearer {TOKEN}"}


# ---- parallel and stop ----------------------------------------------------------------------------------------------
class SlowAgent:
    """Each ask blocks until released; records how many run at once. Controllable like ClaudeCode."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.lock = threading.Lock()
        self.now = 0
        self.most = 0
        self.stopped: list[int] = []
        self.sinks: dict[int, object] = {}
        self.folders: dict[int, workspace.Workspace | None] = {}

    def route(self, prompt: str, local: bool = False) -> str:
        return "sonnet"

    def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
        sink = self.sinks.get(threading.get_ident())
        if callable(sink):
            sink("half an answer", ("Read notes.md",))
        self.release.wait(5)
        with self.lock:
            self.now -= 1
        if threading.get_ident() in self.stopped:
            return RunResult(tasks.STOPPED_ANSWER, False)
        return RunResult("answer to " + prompt.splitlines()[-1], True)

    def review(self, prompt: str) -> RunResult:
        return RunResult("", True)

    def watch(self, ident: int, sink: object) -> None:
        self.sinks[ident] = sink

    def unwatch(self, ident: int) -> None:
        self.sinks.pop(ident, None)

    def stop(self, ident: int) -> bool:
        self.stopped.append(ident)
        self.release.set()
        return True

    def use_folder(self, ident: int, ws: workspace.Workspace | None) -> None:
        self.folders[ident] = ws


def _wait(cond: object, seconds: float = 3.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if callable(cond) and cond():
            return
        time.sleep(0.01)
    raise AssertionError("timed out")


def test_chats_run_in_parallel_up_to_the_limit_and_one_at_a_time_within_a_chat() -> None:
    agent = SlowAgent()
    queue = TaskQueue(agent, ConversationStore())
    started = [queue.submit(f"/sonnet q{i}") for i in range(4)]  # four chats
    same_chat = queue.submit("/sonnet again", started[0].conversation_id if started[0] else None)
    _wait(lambda: agent.now == tasks.MAX_PARALLEL)
    time.sleep(0.05)
    assert agent.most == tasks.MAX_PARALLEL
    running = queue.get(started[0].id) if started[0] else None
    assert running is not None and running.state == "running"
    assert running.partial == "half an answer" and running.steps == ("Read notes.md",)  # streamed so far
    agent.release.set()
    _wait(lambda: all((t := queue.get(x.id)) is not None and t.state == "done" for x in [*started, same_chat] if x))


def test_stop_ends_a_running_request_and_a_queued_one_never_starts() -> None:
    agent = SlowAgent()
    queue = TaskQueue(agent, ConversationStore())
    first = queue.submit("/sonnet long job")
    assert first is not None
    _wait(lambda: agent.now == 1)
    queued = queue.submit("/sonnet next", first.conversation_id)
    assert queued is not None
    cancelled = queue.cancel(queued.id)
    assert cancelled is not None and cancelled.state == "cancelled"
    queue.cancel(first.id)
    _wait(lambda: (t := queue.get(first.id)) is not None and t.state == "cancelled")
    done = queue.get(first.id)
    assert done is not None and done.answer == tasks.STOPPED_ANSWER
    chat = queue.conversations.get(first.conversation_id)
    assert chat is not None and [t.text for t in chat.turns] == ["/sonnet long job", "Stopped."]
    assert queue.cancel("nope") is None


def test_the_memory_review_waits_for_running_requests() -> None:
    gate = tasks.Gate(slots=2)
    order: list[str] = []
    with gate.shared():
        def review() -> None:
            gate.acquire()
            order.append("review")
            gate.release()

        thread = threading.Thread(target=review)
        thread.start()
        time.sleep(0.05)
        order.append("request done")
    thread.join(2)
    assert order == ["request done", "review"]
    with gate.shared():
        assert gate.acquire(blocking=False) is False  # the self-update skips while a request runs


# ---- streaming --------------------------------------------------------------------------------------------------------
STREAM = [
    {"type": "system", "subtype": "init"},
    {"type": "stream_event", "parent_tool_use_id": None, "event": {"type": "message_start"}},
    {"type": "stream_event", "parent_tool_use_id": None,
     "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Let me look"}}},
    {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "C:/Vault/Hub.md"}}]}},
    {"type": "assistant", "parent_tool_use_id": "t1", "message": {"content": [
        {"type": "tool_use", "name": "Bash", "input": {"command": "pytest -q\nmore"}}]}},
    {"type": "stream_event", "parent_tool_use_id": "t1",
     "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "subagent text"}}},
    {"type": "stream_event", "parent_tool_use_id": None, "event": {"type": "message_start"}},
    {"type": "stream_event", "parent_tool_use_id": None,
     "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Done: "}}},
    {"type": "stream_event", "parent_tool_use_id": None,
     "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "all good"}}},
    {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": 1796136600,
                                                     "unifiedWindows": {"five_hour": {"utilization": 0.14}}}},
    {"type": "result", "result": "Done: all good", "is_error": False, "total_cost_usd": 0.01,
     "usage": {"input_tokens": 3, "output_tokens": 5}},
]


def test_the_stream_shows_the_answer_and_the_tools_as_they_happen() -> None:
    seen: list[tuple[str, tuple[str, ...]]] = []
    reader = tasks.StreamReader(lambda text, steps: seen.append((text, steps)))
    for event in STREAM:
        reader.feed(json.dumps(event) + "\n")
    reader.feed("not json\n")
    assert seen[0] == ("Let me look", ())
    assert ("Let me look", ("Read: C:/Vault/Hub.md",)) in seen
    assert seen[-1] == ("Done: all good", ("Read: C:/Vault/Hub.md", "↳ Bash: pytest -q"))
    assert all("subagent text" not in text for text, _ in seen)
    result = tasks.parse_output(reader.final)
    assert result.ok and result.answer == "Done: all good" and result.output_tokens == 5
    assert reader.rate_limit is not None
    check = usage_check(reader.rate_limit)
    assert check.ok and check.value.startswith("14% of 5 h · resets ")


def test_telegram_shows_progress_then_the_answer() -> None:
    assert progress_text("", ()) == "⏳ Working…\n\n/stop to stop"
    shown = progress_text("x" * 5000, ("Bash: pytest",))
    assert shown.startswith("⏳ Working… · Bash: pytest") and len(shown) < 3200


def test_stop_on_telegram_cancels_the_chats_requests(tmp_path: Path) -> None:
    agent = SlowAgent()
    bot = FakeBot()
    api = BotApi("123:abc", httpx.Client(transport=httpx.MockTransport(bot.handle)))
    queue = TaskQueue(agent, ConversationStore())
    channel = TelegramChannel(api, ME, queue, tmp_path / "t.json", sleep=lambda s: time.sleep(0.01))
    bot.updates = [text_update(1, "/sonnet long job")]
    channel.poll_once()
    _wait(lambda: agent.now == 1)
    bot.updates = [text_update(2, "/stop")]
    channel.poll_once()
    _wait(lambda: "Stopped." in bot.sent())


# ---- files ------------------------------------------------------------------------------------------------------------
def test_uploads_are_saved_safely_and_resolved_by_id(tmp_path: Path) -> None:
    folder = tmp_path / "uploads"
    path = uploads.save(folder, r"..\..\Windows\מטלה 3.pdf", b"%PDF")
    assert path.parent == folder and path.name.endswith("-מטלה 3.pdf")
    assert uploads.resolve(folder, path.name) == path
    assert uploads.resolve(folder, "../secret") is None and uploads.resolve(folder, "x") is None
    assert "Read tool" in uploads.attach_note([path]) and str(path) in uploads.attach_note([path])
    old = uploads.save(folder, "old.png", b"x")
    os.utime(old, (0, 0))
    assert uploads.clean(folder) == 1 and path.exists() and not old.exists()


def test_a_request_with_files_says_where_they_are(tmp_path: Path) -> None:
    queue = TaskQueue(EchoAgent(), ConversationStore())
    app = create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False, queue,
                     uploads_dir=tmp_path / "uploads")
    client = TestClient(app)
    data = "data:application/pdf;base64," + base64.b64encode(b"%PDF-1.7 hw").decode()
    uploaded = client.post("/api/uploads", json={"name": "hw3.pdf", "data": data}, headers=AUTH).json()
    assert uploaded["bytes"] == 11
    task = client.post("/api/tasks", json={"prompt": "solve question 1", "attachments": [uploaded["id"]]},
                       headers=AUTH).json()
    sent = queue.get(task["id"])
    assert sent is not None and sent.prompt.startswith("solve question 1") and uploaded["id"] in sent.prompt
    gone = client.post("/api/tasks", json={"prompt": "x", "attachments": ["0123456789-missing.pdf"]}, headers=AUTH)
    assert gone.status_code == 400
    bad = client.post("/api/uploads", json={"name": "x", "data": "!!!"}, headers=AUTH)
    assert bad.status_code == 400


def test_a_photo_on_telegram_becomes_a_request_with_the_file(tmp_path: Path) -> None:
    bot = FakeBot()
    api = BotApi("123:abc", httpx.Client(transport=httpx.MockTransport(bot.handle)))
    agent = EchoAgent()
    queue = TaskQueue(agent, ConversationStore())
    channel = TelegramChannel(api, ME, queue, tmp_path / "t.json", sleep=lambda s: None, background=False,
                              uploads_dir=tmp_path / "uploads")
    photo = {"update_id": 1, "message": {"chat": {"id": int(ME)}, "from": {"id": int(ME)}, "caption": "what is this?",
                                         "photo": [{"file_id": "small"}, {"file_id": "big", "file_size": 15}]}}
    bot.updates = [photo]
    channel.poll_once()
    saved = list((tmp_path / "uploads").iterdir())
    assert len(saved) == 1 and saved[0].read_bytes() == b"OggS fake audio"
    assert queue.conversations.recent()[0].turns[0].text.startswith("what is this?")
    assert str(saved[0]) in queue.conversations.recent()[0].turns[0].text


# ---- working folders ----------------------------------------------------------------------------------------------
def test_a_folder_must_be_a_real_one_inside_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    course = home / "Desktop" / "Assignments" / "Signals"
    course.mkdir(parents=True)
    (home / ".ssh").mkdir()
    assert workspace.check_folder(str(course), home) == course.resolve()
    assert "no folder" in str(workspace.check_folder(str(home / "nope"), home))
    assert "inside your home" in str(workspace.check_folder(str(home), home))
    assert "inside your home" in str(workspace.check_folder(str(tmp_path), home))
    assert "secrets" in str(workspace.check_folder(str(home / ".ssh"), home))


def test_folder_trust_and_untrust(tmp_path: Path) -> None:
    home = tmp_path / "home"
    course = home / "Signals"
    course.mkdir(parents=True)
    spaces = workspace.Workspaces(tmp_path / "ws.json")
    assert "Set a folder first" in str(spaces.command("c1", "/trust", home))
    assert "changes ask first" in str(spaces.command("c1", f"/folder {course}", home))
    assert "Trusted" in str(spaces.command("c1", "/trust", home))
    again = workspace.Workspaces(tmp_path / "ws.json")  # kept on disk
    assert again.get("c1") == workspace.Workspace(course.resolve(), True)
    assert "Not trusted" in str(again.command("c1", "/untrust", home))
    assert again.command("c1", "hello", home) is None
    assert "no working folder" in str(again.command("c1", "/folder off", home))


def test_a_trusted_folder_is_added_and_its_edits_and_commands_need_no_approval(tmp_path: Path) -> None:
    folder = tmp_path / "Signals"
    folder.mkdir()
    agent = tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c", instructions="x",
                             approvals_config=tmp_path / "mcp.json")
    plain = agent.ask_args("s", False, "sonnet", workspace=workspace.Workspace(folder))
    assert str(folder) in plain and "Bash(python:*)" not in plain
    assert "Each change in it waits" in plain[plain.index("--append-system-prompt") + 1]
    trusted = agent.ask_args("s", False, "sonnet", workspace=workspace.Workspace(folder, True))
    assert "Bash(python:*)" in trusted and "Bash(xelatex:*)" in trusted
    assert any(a.startswith("Edit(//") and a.endswith("/**)") and "Signals" in a for a in trusted)
    read_only = tasks.ClaudeCode(workdir=Path("v"), exe="c", instructions="x")
    off = read_only.ask_args("s", False, "sonnet", workspace=workspace.Workspace(folder, True))
    assert "Bash(python:*)" not in off  # changes off: trust gives nothing


def test_the_chats_folder_reaches_its_run_and_the_api_sets_it() -> None:
    course = Path.home() / "Desktop"
    agent = SlowAgent()
    agent.release.set()
    spaces = workspace.Workspaces(None)
    queue = TaskQueue(agent, ConversationStore(), workspaces=spaces)
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   queue))
    if not course.is_dir():
        return
    made = client.post("/api/workspace", json={"command": f"/folder {course}"}, headers=AUTH).json()
    cid = made["conversation_id"]
    assert "📁" in made["text"]
    assert client.get(f"/api/conversations/{cid}", headers=AUTH).json()["workspace"].startswith("📁")
    task = queue.submit("/sonnet list the files", cid, start=False)
    assert task is not None
    queue.run(task.id)
    assert list(agent.folders.values()) == [workspace.Workspace(course.resolve())]
    assert client.post("/api/workspace", json={"command": "hello"}, headers=AUTH).status_code == 400


def test_the_apps_microphone_is_transcribed_by_the_brain(tmp_path: Path) -> None:
    heard: list[bytes] = []

    def fake(path: Path) -> str | None:
        heard.append(path.read_bytes())
        return " hello Jarvis "

    queue = TaskQueue(EchoAgent(), ConversationStore())
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   queue, transcriber=fake, voice_dir=tmp_path / "voice"))
    clip = "data:audio/wav;base64," + base64.b64encode(b"RIFF" + b"\0" * 2000).decode()
    assert client.post("/api/transcribe", json={"data": clip}, headers=AUTH).json() == {"text": "hello Jarvis"}
    assert heard and not list((tmp_path / "voice").iterdir())  # the clip is deleted right after
    assert client.post("/api/transcribe", json={"data": clip, "mime": "video/mp4"}, headers=AUTH).status_code == 400
    tiny = base64.b64encode(b"RIFF").decode()
    assert client.post("/api/transcribe", json={"data": tiny}, headers=AUTH).json() == {"text": ""}
    no_gemini = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                      queue))
    assert no_gemini.post("/api/transcribe", json={"data": clip}, headers=AUTH).status_code == 503


def test_the_neural_voice_route_and_its_fallback() -> None:
    from jarvis.brain import tts
    said: list[str] = []

    def speaker(text: str) -> bytes:
        said.append(text)
        if "fail" in text:
            raise RuntimeError("service down")
        return b"ID3 fake mp3"

    queue = TaskQueue(EchoAgent(), ConversationStore())
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   queue, speaker=speaker))
    ok = client.post("/api/speak", json={"text": "Good afternoon."}, headers=AUTH)
    assert ok.status_code == 200 and ok.headers["content-type"] == "audio/mpeg" and ok.content == b"ID3 fake mp3"
    assert client.post("/api/speak", json={"text": "please fail"}, headers=AUTH).status_code == 502
    assert client.post("/api/speak", json={"text": ""}, headers=AUTH).status_code == 422
    assert client.post("/api/speak", json={"text": "x"}).status_code == 401
    off = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False, queue))
    assert off.post("/api/speak", json={"text": "hi"}, headers=AUTH).status_code == 503
    assert tts.voice_for("שלום") == tts.DEFAULT_HE and tts.voice_for("hello") == tts.DEFAULT_EN
