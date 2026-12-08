"""Gemini through the user's Google AI Pro subscription: Antigravity CLI (`agy`), run headless and read-only.

Gemini CLI stopped serving AI Pro accounts in June 2026; its replacement is Antigravity CLI, logged in with
the user's Google account (no API key). Jarvis uses it two ways: Claude calls the `ask_gemini` MCP tool
(gemini_mcp.py) when a part of a request fits Gemini better, and the router can hand a whole request to
Gemini (`gemini`, or `/gemini` by hand).

Read-only, always. Unlike Claude Code, `agy -p` writes files and runs commands without asking (tested), so
every run gets session settings (`--settings`, never saved to the user's own settings) that pin the default
agent mode and deny `write_file`, `command`, MCP and browser actions; reads stay inside the workspace and the
added folders. Tested: with these settings a write and a mkdir were refused and nothing was created.

`agy -p --output-format json` prints one JSON line and then does not exit (agy 1.5.20 on Windows), so the
runner reads until that line and ends the process itself.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from jarvis.brain.conversations import Turn
from jarvis.brain.tasks import GEMINI, MEMORY_INDEX, RunResult

MODELS: Final = {  # the tool's model names -> agy model ids (`agy models`)
    "pro": "gemini-4-hydrogen-high",
    # The fast one. Gemini 3.8 Flash left Antigravity on 1.12.2026; Hydrogen at low effort took its place.
    "flash": "gemini-4-hydrogen-low",
}
UNKNOWN_MODEL: Final = "is not recognized as a known model"  # agy's answer when a model id was withdrawn
DEFAULT_MODEL: Final = "pro"
TIMEOUT_SECONDS: Final = 600
MAX_ANSWER_CHARS: Final = 60_000
# The prompt goes on the command line, which Windows caps at 32,767 characters with everything else on it.
# Files are passed by path and Gemini reads them itself, so a prompt never needs to carry a document.
MAX_PROMPT_CHARS: Final = 24_000

READ_ONLY_SETTINGS: Final = {
    "agentMode": "",  # unset means "auto" in print mode, which accepts file edits on its own
    "toolPermission": "request-review",
    "allowNonWorkspaceAccess": False,
    "permissions": {
        "allow": ["read_file(*)"],
        "ask": [],
        "deny": ["write_file(*)", "command(*)", "unsandboxed(*)", "mcp(*)", "execute_url(*)"],
    },
}


@dataclass(frozen=True, slots=True)
class GeminiAnswer:
    text: str
    ok: bool
    model: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None


def find_agy() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    local = Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"
    return str(local) if local.is_file() else None


def write_settings(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(READ_ONLY_SETTINGS, indent=2), encoding="utf-8")
    return path


def parse_answer(line: str, model: str) -> GeminiAnswer:
    """The JSON line of `agy -p --output-format json`."""
    try:
        data = json.loads(line)
    except json.JSONDecodeError:
        return GeminiAnswer(f"Gemini gave no readable answer. {line.strip()[-300:]}".strip(), False, model)
    if not isinstance(data, dict):
        return GeminiAnswer("Gemini gave no readable answer.", False, model)
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    assert isinstance(usage, dict)
    text = str(data.get("response") or data.get("error") or "").strip()[:MAX_ANSWER_CHARS]
    ok = data.get("status") == "SUCCESS" and bool(text)
    return GeminiAnswer(text or "Gemini answered with no text.", ok, model,
                        usage.get("input_tokens") if isinstance(usage.get("input_tokens"), int) else None,
                        usage.get("output_tokens") if isinstance(usage.get("output_tokens"), int) else None)


@dataclass(frozen=True, slots=True)
class QuotaBucket:
    """One quota window of the user's Gemini plan, as `agy usage` reports it."""

    window: str  # "weekly" or "five_hour"
    remaining: float  # 0..1
    reset_at: str  # ISO time, UTC


def parse_usage(text: str) -> list[QuotaBucket]:
    """The buckets in the JSON of `agy usage --json`; an empty list when it is not readable."""
    try:
        data = json.loads(text)
        groups = data["command"]["data"]["groups"]
        found = [
            QuotaBucket(str(bucket["window"]), float(bucket["remaining_fraction"]), str(bucket.get("reset_time", "")))
            for group in groups for bucket in group["buckets"]
        ]
    except (ValueError, KeyError, TypeError):
        return []
    return found


class UsageReader:
    """The Gemini quota, read with `agy usage --json` (no model call, about 5 s) at most every `ttl` seconds.

    `get` never waits: it returns the last reading and starts a refresh on a thread when that is old.
    """

    def __init__(self, exe: str | None, ttl: float = 120.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._exe = exe
        self._ttl = ttl
        self._clock = clock
        self._buckets: list[QuotaBucket] = []
        self._read_at: float | None = None
        self._busy = False
        self._lock = threading.Lock()

    def get(self) -> list[QuotaBucket]:
        with self._lock:
            stale = self._read_at is None or self._clock() - self._read_at > self._ttl
            if self._exe is not None and stale and not self._busy:
                self._busy = True
                threading.Thread(target=self._refresh, daemon=True).start()
            return list(self._buckets)

    def _refresh(self) -> None:
        buckets: list[QuotaBucket] = []
        try:
            done = subprocess.run([self._exe or "agy", "usage", "--json"], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=30, check=False)
            buckets = parse_usage(done.stdout)
        except (OSError, subprocess.SubprocessError):
            pass
        with self._lock:
            if buckets:
                self._buckets = buckets
            self._read_at = self._clock()
            self._busy = False


@dataclass(frozen=True, slots=True)
class GeminiCli:
    """One read-only `agy -p` run per question, from `workdir` with `extra_dirs` readable."""

    settings: Path  # write_settings(...)
    workdir: Path
    extra_dirs: tuple[Path, ...] = ()
    exe: str | None = field(default_factory=find_agy)

    def available(self) -> bool:
        return self.exe is not None and self.settings.is_file()

    def args(self, prompt: str, model: str, timeout: int) -> list[str]:
        if len(prompt) > MAX_PROMPT_CHARS:
            prompt = prompt[:MAX_PROMPT_CHARS] + "\n[cut: the request was too long; ask for the rest by file path]"
        args = [self.exe or "agy", "-p", prompt, "--output-format", "json", "--model", MODELS.get(model, model),
                "--print-timeout", f"{max(30, timeout - 10)}s", "--disable-slash-commands", "--sandbox",
                "--settings", str(self.settings)]
        for directory in self.extra_dirs:
            args += ["--add-dir", str(directory)]
        return args

    def ask(self, prompt: str, model: str = DEFAULT_MODEL, timeout: int = TIMEOUT_SECONDS) -> GeminiAnswer:
        answer = self._ask_once(prompt, model, timeout)
        if not answer.ok and UNKNOWN_MODEL in answer.text and model != DEFAULT_MODEL:
            # Google withdraws model ids now and then; the strong one is the safest stand-in.
            return self._ask_once(prompt, DEFAULT_MODEL, timeout)
        return answer

    def _ask_once(self, prompt: str, model: str, timeout: int) -> GeminiAnswer:
        if not self.available():
            return GeminiAnswer("Gemini (Antigravity CLI) is not installed or set up on this computer.", False, model)
        try:
            process = subprocess.Popen(self.args(prompt, model, timeout), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd=self.workdir)
        except OSError as exc:
            return GeminiAnswer(f"Gemini could not start: {exc}", False, model)
        timer = threading.Timer(timeout, process.kill)
        timer.start()
        line = ""
        try:
            assert process.stdout is not None
            for raw in process.stdout:
                text = raw.decode("utf-8", errors="replace").strip()
                if text.startswith("{"):
                    line = text
                    break
        finally:
            timer.cancel()
            process.kill()  # agy prints its answer and then does not exit by itself
            process.wait()
        if not line:
            return GeminiAnswer(f"Gemini gave no answer within {timeout // 60} minutes.", False, model)
        return parse_answer(line, model)


TOOL_INSTRUCTIONS: Final = (
    "Gemini: you can ask Google's Gemini with the ask_gemini tool, model pro (Gemini 4, strong, with a very "
    "large context) or flash (fast and cheap). Use it whenever it fits a part better than you or your team: "
    "reading very long documents or many files at once, PDFs and images, a second opinion on a hard answer, or "
    "a fresh angle on a problem. Give it a self-contained question with the full paths of the files to read, "
    "never the documents themselves; it can read the vault and the projects but changes nothing. Subagents "
    "can call it too. Check what it says before you rely on it, and say in your answer which part came from "
    "Gemini."
)


@dataclass(frozen=True, slots=True)
class GeminiChat:
    """A whole request answered by Gemini (the router's `gemini`), with the memory index and the chat so far.
    Like the local model it has no Claude session, so the next Claude turn gets these turns as history."""

    cli: GeminiCli
    memory: Path | None = None  # the vault's memory folder; read, never written

    def available(self) -> bool:
        return self.cli.available()

    def chat(self, prompt: str, history: Sequence[Turn]) -> RunResult:
        memory = ""
        if self.memory is not None:
            try:
                memory = (self.memory / MEMORY_INDEX).read_text(encoding="utf-8")
            except OSError:
                memory = ""
        turns = [("User" if t.role == "user" else "Jarvis", t.text) for t in history if t.role == "user" or t.ok]
        answer = self.cli.ask(history_prompt(prompt, memory, turns[-12:]), DEFAULT_MODEL)
        return RunResult(answer.text, answer.ok, input_tokens=answer.input_tokens,
                         output_tokens=answer.output_tokens, model=GEMINI)


TRANSCRIBE_PROMPT: Final = (
    "Transcribe the speech in the audio file {name} in this folder, word for word, in the language it is "
    "spoken (Hebrew or English). Reply with the transcript only, nothing else. If there is no speech, reply "
    "with the single word NOSPEECH."
)


def transcriber(settings: Path, folder: Path) -> Callable[[Path], str | None]:
    """Speech to text for Telegram voice messages, with Gemini reading the audio file (tested: a WAV of an
    English sentence came back word for word in 11 s). Read-only like every Gemini run here."""
    cli = GeminiCli(settings, folder)

    def transcribe(audio: Path) -> str | None:
        answer = cli.ask(TRANSCRIBE_PROMPT.format(name=audio.name), "flash", timeout=180)
        text = answer.text.strip()
        return text if answer.ok and text and text != "NOSPEECH" else None

    return transcribe


def history_prompt(prompt: str, memory: str, turns: Sequence[tuple[str, str]]) -> str:
    """A whole request for Gemini: the memory index and the chat so far go in front, since agy keeps no
    session for Jarvis. `turns` are (who, text) pairs, newest last."""
    parts = ["You are Jarvis, the user's personal assistant, answering in the Jarvis interface through Gemini. "
             "You can read files but change nothing. Answer in the language of the request. Be concise. "
             "Write equations in LaTeX, inline as \\( ... \\) and on their own line as $$ ... $$, never with a "
             "single dollar sign."]
    if memory.strip():
        parts.append(f"Background from your memory note. Use it, but do not reply to it:\n<jarvis_memory>\n"
                     f"{memory.strip()[:6000]}\n</jarvis_memory>")
    if turns:
        lines = "\n\n".join(f"{who}: {text}" for who, text in turns)[-12000:]
        parts.append(f"Earlier in this chat:\n<earlier_turns>\n{lines}\n</earlier_turns>")
    parts.append(f"The user's request:\n{prompt}")
    return "\n\n".join(parts)
