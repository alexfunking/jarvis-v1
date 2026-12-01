"""Telegram as Jarvis's main channel (Worker Plan, stage T): write to Jarvis from anywhere, approve from the phone.

Jarvis has his own bot (`JARVIS_TELEGRAM_TOKEN`), separate from job-finder's: job-finder reads its bot's updates
to collect the digest buttons, and Telegram gives a bot's updates to one reader only. The bot answers one chat,
the user's (`JARVIS_TELEGRAM_CHAT_ID`, else job-finder's TELEGRAM_CHAT_ID); everything else is ignored and
never logged.

A text message is a request, checked like one from the HUD (`tasks.prompt_problem`), in a chat of its own that
the HUD lists too (`/new` starts another). The answer comes back as plain text, split under Telegram's limit.
While a request runs, the approvals it waits for are sent with APPROVE and REJECT buttons, and a press decides
them as the HUD would. Requests run on worker threads, so presses are read while Claude works.

Only one computer reads the bot at a time: `should_listen` is true on the desktop and, on the laptop, only while
the desktop is unreachable. A second reader gets HTTP 409 from Telegram, which just waits.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import httpx

from jarvis.brain.approvals import PENDING, ApprovalStore
from jarvis.brain.mcps import McpRegistry, summary_lines
from jarvis.brain.tasks import TaskQueue, prompt_problem

POLL_SECONDS: Final = 25  # Telegram's long poll
CHUNK: Final = 3900  # under Telegram's 4096-character message limit
TASK_WAIT_SECONDS: Final = 21 * 60
APPROVAL_CHECK_SECONDS: Final = 2.0
NOT_LISTENING_SECONDS: Final = 3.0
ACK_SECONDS: Final = 8.0  # a request still running after this gets a short "On it…"
MAX_VOICE_BYTES: Final = 10_000_000  # Telegram's voice notes are small; this is minutes of speech
MAX_VOICE_SECONDS: Final = 5 * 60

Transcriber = Callable[[Path], "str | None"]  # an audio file -> the words, or None when it failed
HELP: Final = (
    "I'm Jarvis. Write to me as you would in the HUD; /new starts a new chat. "
    "/opus, /sonnet, /haiku, /gemini or /team at the start choose who answers. "
    "When I want to change something you get APPROVE and REJECT buttons here. /mcps lists the tools I made."
)


class TelegramError(Exception):
    def __init__(self, status: int, description: str) -> None:
        super().__init__(f"Telegram {status}: {description}")
        self.status = status


class BotApi:
    """The few Bot API methods Jarvis needs. `http` is injected in tests."""

    def __init__(self, token: str, http: httpx.Client | None = None) -> None:
        self._base = f"https://api.telegram.org/bot{token}"
        self._file_base = f"https://api.telegram.org/file/bot{token}"
        self._http = http or httpx.Client()

    def call(self, method: str, payload: Mapping[str, object], timeout: float = 30.0) -> object:
        try:
            response = self._http.post(f"{self._base}/{method}", json=dict(payload), timeout=timeout)
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise TelegramError(0, type(exc).__name__) from exc  # never the URL: it holds the token
        if not isinstance(data, dict) or not data.get("ok"):
            description = data.get("description", "") if isinstance(data, dict) else ""
            raise TelegramError(response.status_code, str(description)[:200])
        return data.get("result")

    def get_updates(self, offset: int, timeout: int = POLL_SECONDS) -> list[dict[str, object]]:
        result = self.call("getUpdates", {"offset": offset, "timeout": timeout,
                                          "allowed_updates": ["message", "callback_query"]}, timeout=timeout + 10)
        return [u for u in result if isinstance(u, dict)] if isinstance(result, list) else []

    def send(self, chat_id: str, text: str, buttons: Sequence[tuple[str, str]] = ()) -> int:
        payload: dict[str, object] = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}
        result = self.call("sendMessage", payload)
        return int(result.get("message_id", 0)) if isinstance(result, dict) else 0

    def edit_text(self, chat_id: str, message_id: int, text: str) -> None:
        self.call("editMessageText", {"chat_id": chat_id, "message_id": message_id, "text": text})

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text})

    def typing(self, chat_id: str) -> None:
        self.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})

    def download(self, file_id: str, max_bytes: int = MAX_VOICE_BYTES) -> bytes:
        """A file the user sent (a voice message), through getFile; refused when too large."""
        result = self.call("getFile", {"file_id": file_id})
        if not isinstance(result, dict) or not isinstance(result.get("file_path"), str):
            raise TelegramError(0, "no file path")
        size = result.get("file_size")
        if isinstance(size, int) and size > max_bytes:
            raise TelegramError(0, "file too large")
        try:
            response = self._http.get(f"{self._file_base}/{result['file_path']}", timeout=60.0)
        except httpx.HTTPError as exc:
            raise TelegramError(0, type(exc).__name__) from exc
        if response.status_code != 200 or len(response.content) > max_bytes:
            raise TelegramError(response.status_code, "download failed")
        return response.content


def chunks(text: str, size: int = CHUNK) -> list[str]:
    """`text` in pieces under Telegram's limit, cut at a line break where one is near."""
    pieces: list[str] = []
    while len(text) > size:
        cut = text.rfind("\n", size // 2, size)
        cut = cut if cut > 0 else size
        pieces.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return [*pieces, text] if text else pieces or [""]


@dataclass(slots=True)
class ChannelState:
    offset: int = 0
    conversation_id: str = ""

    @classmethod
    def load(cls, path: Path) -> ChannelState:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(int(data.get("offset", 0)), str(data.get("conversation_id", "")))
        except (OSError, ValueError, AttributeError, TypeError):
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"offset": self.offset, "conversation_id": self.conversation_id}),
                        encoding="utf-8")


class TelegramChannel:
    def __init__(self, api: BotApi, chat_id: str, queue: TaskQueue, state_path: Path,
                 approvals: ApprovalStore | None = None, should_listen: Callable[[], bool] = lambda: True,
                 sleep: Callable[[float], None] = time.sleep, background: bool = True,
                 transcriber: Transcriber | None = None, voice_dir: Path | None = None,
                 mcps: McpRegistry | None = None) -> None:
        self._mcps = mcps
        self._transcriber = transcriber
        self._voice_dir = voice_dir
        self._api = api
        self._chat = str(chat_id)
        self._queue = queue
        self._state_path = state_path
        self._state = ChannelState.load(state_path)
        self._approvals = approvals
        self._should_listen = should_listen
        self._sleep = sleep
        self._background = background  # False in tests: requests run inline
        self._announced: dict[str, int] = {}  # approval id -> the message that shows it
        self._lock = threading.Lock()

    # ---- reading the bot ------------------------------------------------------------------------------------
    def poll_once(self, timeout: int = POLL_SECONDS) -> int:
        """One long poll; returns how many updates were handled."""
        updates = self._api.get_updates(self._state.offset, timeout)
        for update in updates:
            update_id = update.get("update_id")
            if isinstance(update_id, int):
                self._state.offset = max(self._state.offset, update_id + 1)
            self.handle(update)
        if updates:
            self._state.save(self._state_path)
        return len(updates)

    def handle(self, update: Mapping[str, object]) -> None:
        message, callback = update.get("message"), update.get("callback_query")
        if isinstance(callback, Mapping):
            self._on_press(callback)
        elif isinstance(message, Mapping):
            chat = message.get("chat")
            if not isinstance(chat, Mapping) or str(chat.get("id")) != self._chat:
                return  # someone else: ignored, and nothing about it is logged
            text = message.get("text")
            voice = message.get("voice") or message.get("audio")
            if isinstance(text, str):
                self._on_text(text.strip())
            elif isinstance(voice, Mapping):
                if self._background:
                    threading.Thread(target=self._on_voice, args=(dict(voice),), daemon=True).start()
                else:
                    self._on_voice(voice)

    def _on_voice(self, voice: Mapping[str, object]) -> None:
        """A voice message: download, transcribe, show what was heard, then handle it as typed text. The audio
        goes to Gemini to be transcribed (as the HUD's microphone goes to the browser's service) and is deleted
        right after."""
        if self._transcriber is None or self._voice_dir is None:
            self._api.send(self._chat, "I can't hear voice messages on this computer (no Gemini); please type it.")
            return
        duration = voice.get("duration")
        if isinstance(duration, int) and duration > MAX_VOICE_SECONDS:
            self._api.send(self._chat, "That's longer than 5 minutes; please send a shorter one.")
            return
        file_id = str(voice.get("file_id", ""))
        self._voice_dir.mkdir(parents=True, exist_ok=True)
        path = self._voice_dir / f"voice-{uuid.uuid4().hex[:12]}.ogg"
        try:
            self._quietly(lambda: self._api.typing(self._chat))
            path.write_bytes(self._api.download(file_id))
            heard = self._transcriber(path)
        except TelegramError:
            heard = None
        finally:
            path.unlink(missing_ok=True)
        if not heard or not heard.strip():
            self._api.send(self._chat, "I couldn't make out that voice message; please try again or type it.")
            return
        self._api.send(self._chat, f"🎤 I heard: {heard.strip()}")
        self._on_text(heard.strip())

    def _on_text(self, text: str) -> None:
        if text in ("/start", "/help"):
            self._api.send(self._chat, HELP)
            return
        if text == "/mcps":
            lines = summary_lines(self._mcps.infos()) if self._mcps is not None else ["MCP servers are off here."]
            self._api.send(self._chat, "\n".join(lines))
            return
        if text == "/new":
            with self._lock:
                self._state.conversation_id = ""
                self._state.save(self._state_path)
            self._api.send(self._chat, "New chat. What do you need?")
            return
        problem = prompt_problem(text)
        if problem:
            self._api.send(self._chat, f"I can't send that: {problem}.")
            return
        if self._background:
            threading.Thread(target=self._ask, args=(text,), daemon=True).start()
        else:
            self._ask(text)

    def _ask(self, text: str) -> None:
        with self._lock:
            conversation = self._state.conversation_id or None
        task = self._queue.submit(text, conversation, start=self._background)
        if task is None:  # the chat was deleted in the HUD: start a fresh one
            task = self._queue.submit(text, None, start=self._background)
        if task is None:
            return
        with self._lock:
            self._state.conversation_id = task.conversation_id
            self._state.save(self._state_path)
        if not self._background:
            self._queue.run(task.id)
        started = time.monotonic()
        deadline = started + TASK_WAIT_SECONDS
        last_typing = 0.0
        acknowledged = False
        while True:
            current = self._queue.get(task.id)
            if current is None or current.state in ("done", "failed") or time.monotonic() > deadline:
                break
            if not acknowledged and time.monotonic() - started > ACK_SECONDS:
                # "typing…" alone feels like nothing is happening on a longer request.
                self._quietly(lambda: self._api.send(self._chat, "On it…"))
                acknowledged = True
            if time.monotonic() - last_typing > 4.5:
                self._quietly(lambda: self._api.typing(self._chat))
                last_typing = time.monotonic()
            self._sleep(1.0)
        if current is None:
            return
        if current.state not in ("done", "failed"):
            self._api.send(self._chat, "Still working after 21 minutes; I'll leave it there.")
            return
        answer = current.answer or "Done."
        if current.artifacts:
            answer += "\n\nArtifacts (open them in the HUD): " + ", ".join(current.artifacts)
        for piece in chunks(answer):
            self._api.send(self._chat, piece)

    # ---- approvals as buttons ---------------------------------------------------------------------------------
    def push_approvals(self) -> None:
        """Send each new pending approval with buttons; mark the ones that stopped waiting."""
        if self._approvals is None:
            return
        pending = {a.id: a for a in self._approvals.pending()}
        for approval_id, approval in pending.items():
            if approval_id in self._announced:
                continue
            text = f"APPROVAL NEEDED · {approval.summary}\n\n{approval.detail[:3000]}"
            self._announced[approval_id] = self._api.send(
                self._chat, text, [("APPROVE", f"ap:{approval_id}:y"), ("REJECT", f"ap:{approval_id}:n")])
        for approval_id in [a for a in self._announced if a not in pending]:
            message_id = self._announced.pop(approval_id)
            found = self._approvals.get(approval_id)
            state = found.state if found is not None else "expired"
            if state != PENDING and message_id:
                self._quietly(lambda: self._api.edit_text(self._chat, message_id, f"Approval {state}."))

    def _on_press(self, callback: Mapping[str, object]) -> None:
        callback_id = str(callback.get("id", ""))
        sender = callback.get("from")
        data = str(callback.get("data", ""))
        if not isinstance(sender, Mapping) or str(sender.get("id")) != self._chat:
            return  # only the user's presses count (a private chat's id is the user's id)
        parts = data.split(":")
        if len(parts) != 3 or parts[0] != "ap" or self._approvals is None:
            self._quietly(lambda: self._api.answer_callback(callback_id))
            return
        decided = self._approvals.decide(parts[1], parts[2] == "y")
        state = decided.state if decided is not None else "gone"
        self._quietly(lambda: self._api.answer_callback(callback_id, f"Approval {state}."))

    # ---- running ----------------------------------------------------------------------------------------------
    def run_forever(self) -> None:
        threading.Thread(target=self._approvals_forever, daemon=True).start()
        backoff = 1.0
        while True:
            if not self._should_listen():
                # Checked often: right after a start the first sync decides within seconds, and a message
                # waiting behind a long sleep is what the user feels as delay.
                self._sleep(NOT_LISTENING_SECONDS)
                continue
            try:
                self.poll_once()
                backoff = 1.0
            except TelegramError as exc:
                if exc.status != 409:  # 409: the other computer is reading the bot; just wait
                    print(f"telegram: {exc}", file=sys.stderr)
                self._sleep(min(backoff, 60))
                backoff *= 2
            except Exception as exc:  # the thread must outlive one bad update
                print(f"telegram: {type(exc).__name__}", file=sys.stderr)
                self._sleep(5)

    def _approvals_forever(self) -> None:
        while True:
            if self._should_listen():
                self._quietly(self.push_approvals)
            self._sleep(APPROVAL_CHECK_SECONDS)

    @staticmethod
    def _quietly(action: Callable[[], object]) -> None:
        try:
            action()
        except TelegramError:
            pass
