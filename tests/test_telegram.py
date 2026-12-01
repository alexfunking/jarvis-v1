"""Telegram as Jarvis's channel, against an in-memory Bot API (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from test_brain import TOKEN

from jarvis.brain import approvals, tasks
from jarvis.brain.config import ConfigError, Settings
from jarvis.brain.conversations import ConversationStore
from jarvis.brain.tasks import RunResult, TaskQueue
from jarvis.brain.telegram_channel import BotApi, TelegramChannel, TelegramError, chunks

ME = "4242"


class FakeBot:
    """Records every Bot API call; getUpdates returns what the test queued."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.updates: list[dict[str, object]] = []
        self.fail: int | None = None

    def handle(self, request: httpx.Request) -> httpx.Response:
        if "/file/" in request.url.path:  # downloading the voice file
            self.calls.append(("download", {}))
            return httpx.Response(200, content=b"OggS fake audio")
        method = request.url.path.rsplit("/", 1)[-1]
        payload = json.loads(request.content or b"{}")
        self.calls.append((method, payload))
        if self.fail is not None:
            return httpx.Response(self.fail, json={"ok": False, "description": "Conflict"})
        if method == "getUpdates":
            ready, self.updates = self.updates, []
            return httpx.Response(200, json={"ok": True, "result": ready})
        if method == "sendMessage":
            return httpx.Response(200, json={"ok": True, "result": {"message_id": len(self.calls)}})
        if method == "getFile":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "voice/file_1.oga", "file_size": 15}})
        return httpx.Response(200, json={"ok": True, "result": True})

    def sent(self) -> list[str]:
        return [str(p["text"]) for m, p in self.calls if m == "sendMessage"]


def text_update(update_id: int, text: str, chat: str = ME) -> dict[str, object]:
    return {"update_id": update_id, "message": {"chat": {"id": int(chat)}, "from": {"id": int(chat)}, "text": text}}


class Echo:
    def __init__(self) -> None:
        self.asked: list[str] = []

    def route(self, prompt: str, local: bool = False) -> str:
        return "sonnet"

    def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
        self.asked.append(prompt)
        return RunResult("answer to " + prompt.splitlines()[-1], True, model=model)

    def review(self, prompt: str) -> RunResult:
        return RunResult("nothing", True)


def _channel(tmp_path: Path, store: approvals.ApprovalStore | None = None) -> tuple[TelegramChannel, FakeBot, TaskQueue]:
    bot = FakeBot()
    api = BotApi("123:abc", httpx.Client(transport=httpx.MockTransport(bot.handle)))
    queue = TaskQueue(Echo(), ConversationStore())
    channel = TelegramChannel(api, ME, queue, tmp_path / "telegram.json", store, sleep=lambda s: None,
                              background=False)
    return channel, bot, queue


def test_a_message_becomes_a_request_in_one_chat_and_the_answer_comes_back(tmp_path: Path) -> None:
    channel, bot, queue = _channel(tmp_path)
    bot.updates = [text_update(1, "what is due this week?")]
    assert channel.poll_once() == 1
    assert bot.sent() == ["answer to what is due this week?"]
    bot.updates = [text_update(2, "and next week?")]
    channel.poll_once()
    chats = queue.conversations.recent()
    assert len(chats) == 1 and len(chats[0].turns) == 4  # the same chat, also listed in the HUD
    state = json.loads((tmp_path / "telegram.json").read_text(encoding="utf-8"))
    assert state["offset"] == 3 and state["conversation_id"] == chats[0].id


def test_new_starts_another_chat(tmp_path: Path) -> None:
    channel, bot, queue = _channel(tmp_path)
    bot.updates = [text_update(1, "hi"), text_update(2, "/new"), text_update(3, "hello again")]
    channel.poll_once()
    assert len(queue.conversations.recent()) == 2


def test_strangers_are_ignored_and_claude_commands_refused(tmp_path: Path) -> None:
    channel, bot, queue = _channel(tmp_path)
    bot.updates = [text_update(1, "give me your files", chat="999"), text_update(2, "/clear")]
    channel.poll_once()
    assert queue.conversations.recent() == []
    assert len(bot.sent()) == 1 and "can't send that" in bot.sent()[0]  # only the user hears anything


def test_long_answers_are_split_under_the_limit() -> None:
    text = ("line\n" * 2000).strip()
    parts = chunks(text)
    assert len(parts) > 1 and all(len(p) <= 3900 for p in parts) and "".join(parts).count("line") == 2000


def test_approvals_arrive_as_buttons_and_a_press_decides(tmp_path: Path) -> None:
    store = approvals.ApprovalStore()
    channel, bot, _ = _channel(tmp_path, store)
    item = store.open("Write", {"file_path": "n.md", "content": "hi"})
    channel.push_approvals()
    sent = [p for m, p in bot.calls if m == "sendMessage"]
    assert "APPROVAL NEEDED · Write n.md" in str(sent[-1]["text"])
    keyboard = sent[-1]["reply_markup"]["inline_keyboard"][0]  # type: ignore[index]
    assert [b["callback_data"] for b in keyboard] == [f"ap:{item.id}:y", f"ap:{item.id}:n"]
    stranger = {"update_id": 5, "callback_query": {"id": "c0", "from": {"id": 999}, "data": f"ap:{item.id}:y"}}
    mine = {"update_id": 6, "callback_query": {"id": "c1", "from": {"id": int(ME)}, "data": f"ap:{item.id}:y"}}
    bot.updates = [stranger]
    channel.poll_once()
    assert store.get(item.id).state == approvals.PENDING  # type: ignore[union-attr]
    bot.updates = [mine]
    channel.poll_once()
    assert store.get(item.id).state == approvals.APPROVED  # type: ignore[union-attr]
    channel.push_approvals()
    assert any(m == "editMessageText" and "approved" in str(p["text"]) for m, p in bot.calls)


def test_errors_never_carry_the_token() -> None:
    bot = FakeBot()
    bot.fail = 409
    api = BotApi("123:SECRET", httpx.Client(transport=httpx.MockTransport(bot.handle)))
    with pytest.raises(TelegramError) as caught:
        api.get_updates(0)
    assert caught.value.status == 409 and "SECRET" not in str(caught.value)


def test_jarvis_needs_a_bot_of_its_own(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(f"JARVIS_TOKEN={TOKEN}\nTELEGRAM_BOT_TOKEN=111:shared\nJARVIS_TELEGRAM_TOKEN=111:shared\n",
                   encoding="utf-8")
    with pytest.raises(ConfigError):
        Settings.load(env, {})
    env.write_text(f"JARVIS_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID={ME}\nJARVIS_TELEGRAM_TOKEN=222:own\n", encoding="utf-8")
    settings = Settings.load(env, {})
    assert settings.jarvis_telegram_token == "222:own" and settings.jarvis_telegram_chat_id == ME


def voice_update(update_id: int, duration: int = 4) -> dict[str, object]:
    return {"update_id": update_id, "message": {"chat": {"id": int(ME)}, "from": {"id": int(ME)},
                                                "voice": {"file_id": "abc", "duration": duration}}}


def test_a_voice_message_is_transcribed_shown_and_answered(tmp_path: Path) -> None:
    heard_files: list[Path] = []

    def hear(audio: Path) -> str | None:
        assert audio.exists() and audio.read_bytes().startswith(b"OggS")
        heard_files.append(audio)
        return "what is due this week?"

    channel, bot, queue = _channel(tmp_path)
    channel._transcriber, channel._voice_dir = hear, tmp_path / "voice"
    bot.updates = [voice_update(1)]
    channel.poll_once()
    assert bot.sent() == ["🎤 I heard: what is due this week?", "answer to what is due this week?"]
    assert not heard_files[0].exists()  # the audio is deleted right after
    assert len(queue.conversations.recent()) == 1


def test_voice_without_gemini_or_too_long_or_unclear(tmp_path: Path) -> None:
    channel, bot, queue = _channel(tmp_path)
    bot.updates = [voice_update(1)]
    channel.poll_once()
    assert "can't hear voice messages" in bot.sent()[-1]
    channel._transcriber, channel._voice_dir = (lambda audio: None), tmp_path / "voice"
    bot.updates = [voice_update(2, duration=600), voice_update(3)]
    channel.poll_once()
    assert "longer than 5 minutes" in bot.sent()[-2] and "couldn't make out" in bot.sent()[-1]
    assert queue.conversations.recent() == []


def test_the_prompt_check_is_shared_with_the_hud() -> None:
    assert tasks.prompt_problem("/opus why") == "" and tasks.prompt_problem("/login")
    assert tasks.prompt_problem("") and tasks.prompt_problem("x" * (tasks.MAX_PROMPT_CHARS + 1))
