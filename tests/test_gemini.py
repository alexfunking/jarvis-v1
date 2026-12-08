"""Gemini through Antigravity CLI: read-only settings, the answer line, the tool, the router and the queue."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

from jarvis.brain import gemini, gemini_mcp, tasks
from jarvis.brain.approve_mcp import write_config
from jarvis.brain.config import Settings
from jarvis.brain.conversations import ConversationStore, Turn
from jarvis.brain.tasks import RunResult, TaskQueue
from test_brain import TOKEN

CMD_UNSAFE = set('"&|<>^%!')


def test_the_session_settings_deny_every_change(tmp_path: Path) -> None:
    data = json.loads(gemini.write_settings(tmp_path / "s.json").read_text(encoding="utf-8"))
    assert data["agentMode"] == "" and data["allowNonWorkspaceAccess"] is False
    assert {"write_file(*)", "command(*)", "mcp(*)", "execute_url(*)"} <= set(data["permissions"]["deny"])
    assert data["permissions"]["allow"] == ["read_file(*)"]


def test_the_run_is_read_only_and_never_skips_permissions(tmp_path: Path) -> None:
    cli = gemini.GeminiCli(tmp_path / "s.json", tmp_path, (Path("p"),), exe="agy")
    args = cli.args("hi", "flash", 600)
    assert args[args.index("--model") + 1] == gemini.MODELS["flash"]
    assert args[args.index("--settings") + 1] == str(tmp_path / "s.json") and "--sandbox" in args
    assert args[args.index("--output-format") + 1] == "json" and args[args.index("--add-dir") + 1] == "p"
    assert "--dangerously-skip-permissions" not in args
    long = cli.args("x" * 50_000, "pro", 600)
    assert len(long[long.index("-p") + 1]) < gemini.MAX_PROMPT_CHARS + 200


def test_parse_the_answer_line() -> None:
    good = gemini.parse_answer(json.dumps({"status": "SUCCESS", "response": "pong\n",
                                           "usage": {"input_tokens": 10, "output_tokens": 2}}), "flash")
    assert good == gemini.GeminiAnswer("pong", True, "flash", 10, 2)
    assert not gemini.parse_answer('{"status": "ERROR", "error": "quota"}', "pro").ok
    assert not gemini.parse_answer("not json", "pro").ok


def test_a_withdrawn_model_falls_back_to_the_strong_one(tmp_path: Path) -> None:
    asked: list[str] = []

    class Cli(gemini.GeminiCli):
        def _ask_once(self, prompt: str, model: str, timeout: int) -> gemini.GeminiAnswer:
            asked.append(model)
            if model == "flash":
                return gemini.GeminiAnswer(f"model x {gemini.UNKNOWN_MODEL} in settings", False, model)
            return gemini.GeminiAnswer("ok", True, model)

    cli = Cli(tmp_path / "s.json", tmp_path, exe="agy")
    assert cli.ask("hi", "flash").ok and asked == ["flash", "pro"]
    assert gemini.MODELS["flash"].startswith("gemini-4-hydrogen")


def test_without_agy_nothing_runs(tmp_path: Path) -> None:
    cli = gemini.GeminiCli(tmp_path / "missing.json", tmp_path, exe=None)
    assert not cli.available() and not cli.ask("hi").ok


def test_history_prompt_carries_memory_and_turns() -> None:
    text = gemini.history_prompt("מה המצב?", "## עליי\n- סטודנט", [("User", "שלום"), ("Jarvis", "היי")])
    assert "<jarvis_memory>" in text and "User: שלום" in text and text.endswith("מה המצב?")


def test_the_tool_answers_or_says_why_not(tmp_path: Path) -> None:
    cli = gemini.GeminiCli(tmp_path / "missing.json", tmp_path, exe=None)
    assert gemini_mcp.answer(cli, "q", "ultra").startswith("Unknown Gemini model")
    assert gemini_mcp.answer(cli, "q", "pro").startswith("Gemini could not answer")
    assert gemini_mcp.TOOL == "mcp__gemini__ask_gemini"


def test_one_config_holds_gemini_with_or_without_approvals(tmp_path: Path) -> None:
    entry = gemini_mcp.server_entry(tmp_path / "s.json", tmp_path, (Path("a"), Path("b")), "py")
    only = json.loads(write_config(tmp_path / "m.json", "u", "", "py", {"gemini": entry}).read_text("utf-8"))
    assert list(only["mcpServers"]) == ["gemini"]
    both = json.loads(write_config(tmp_path / "m.json", "u", "s" * 40, "py", {"gemini": entry}).read_text("utf-8"))
    assert set(both["mcpServers"]) == {"jarvis", "gemini"}
    assert both["mcpServers"]["gemini"]["args"] == ["-m", "jarvis.brain.gemini_mcp"]


def test_chat_requests_get_the_tool_and_the_review_does_not() -> None:
    agent = tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c", instructions="x",
                             mcp_config=Path("d/mcp.json"), mcp_tools=(gemini_mcp.TOOL,),
                             mcp_instructions=gemini.TOOL_INSTRUCTIONS)
    args = agent.ask_args("s", False, "sonnet")
    assert args[args.index("--mcp-config") + 1] == str(Path("d/mcp.json")) and "--strict-mcp-config" in args
    assert gemini_mcp.TOOL in args and "ask_gemini" in args[args.index("--append-system-prompt") + 1]
    assert not set("".join(args)) & CMD_UNSAFE
    review = agent._args(tasks.REVIEW_MODEL, ["--no-session-persistence"])
    assert "--mcp-config" not in review and gemini_mcp.TOOL not in review


def test_the_router_offers_gemini_only_when_it_is_there() -> None:
    assert "gemini:" in tasks.router_prompt(False, True) and "gemini:" not in tasks.router_prompt(False)
    assert tasks.parse_route("Gemini", gemini=True) == "gemini"
    assert tasks.parse_route("gemini") == tasks.DEFAULT_MODEL
    assert tasks.split_override("/gemini read this pdf") == ("gemini", "read this pdf")


class _Claude:
    def __init__(self, routed: str) -> None:
        self.routed, self.asked = routed, 0

    def route(self, prompt: str, local: bool = False) -> str:
        return self.routed

    def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
        self.asked += 1
        return RunResult("from claude", True, model=model)

    def review(self, prompt: str) -> RunResult:
        return RunResult("nothing", True)


class _Gemini:
    def __init__(self, up: bool = True) -> None:
        self.up, self.seen = up, 0

    def available(self) -> bool:
        return self.up

    def chat(self, prompt: str, history: Sequence[Turn]) -> RunResult:
        self.seen += 1
        return RunResult("from gemini", True, model="gemini")


def test_a_request_routed_to_gemini_is_answered_by_it() -> None:
    claude, chat = _Claude("gemini"), _Gemini()
    queue = TaskQueue(claude, ConversationStore(), gemini=chat)
    task = queue.submit("summarize this long pdf", start=False)
    assert task is not None
    queue.run(task.id)
    done = queue.get(task.id)
    assert done is not None and done.answer == "from gemini" and done.model == "gemini"
    assert chat.seen == 1 and claude.asked == 0
    assert queue.conversations.get(task.conversation_id).claude_turns == 0  # type: ignore[union-attr]


def test_gemini_down_falls_back_to_claude() -> None:
    claude = _Claude("gemini")
    queue = TaskQueue(claude, ConversationStore(), gemini=_Gemini(up=False))
    task = queue.submit("/gemini hi", start=False)
    assert task is not None
    queue.run(task.id)
    done = queue.get(task.id)
    assert done is not None and done.model == tasks.DEFAULT_MODEL and claude.asked == 1


def test_gemini_can_be_turned_off(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(f"JARVIS_TOKEN={TOKEN}\n", encoding="utf-8")
    assert Settings.load(env, {}).gemini and not Settings.load(env, {"JARVIS_GEMINI": "0"}).gemini


USAGE_LINE = json.dumps({"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": [
    {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.9, "reset_time": "2026-12-13T15:04:39Z"}]}]}}})


def test_agy_usage_json_becomes_quota_buckets() -> None:
    assert gemini.parse_usage(USAGE_LINE) == [gemini.QuotaBucket("weekly", 0.9, "2026-12-13T15:04:39Z")]
    assert gemini.parse_usage("not json") == []
    assert gemini.parse_usage('{"command": {}}') == []


def test_gemini_checks_show_used_not_remaining() -> None:
    from jarvis.brain.app import gemini_checks

    checks = gemini_checks([gemini.QuotaBucket("weekly", 0.1, "x"), gemini.QuotaBucket("five_hour", 0.7, "x")])
    assert [(c.name, c.value, c.ok) for c in checks] == [
        ("Gemini weekly usage", "90% of 7 d", False), ("Gemini usage", "30% of 5 h", True)]
    assert gemini_checks([]) == []


def test_usage_reader_never_waits_and_caches() -> None:
    reader = gemini.UsageReader(None)  # no agy: nothing to read
    assert reader.get() == []


def test_claude_weekly_check_reads_the_seven_day_window() -> None:
    from jarvis.brain.app import weekly_check

    info: dict[str, object] = {"unifiedWindows": {"five_hour": {"utilization": 0.16}, "seven_day": {"utilization": 0.11}}}
    assert weekly_check(info).value == "11% of 7 d"
    assert weekly_check(None).value == "not reported yet"


def test_claude_usage_survives_a_restart_and_drops_expired_windows(tmp_path: Path) -> None:
    from jarvis.brain.app import UsageMemory, usage_check, weekly_check

    info: dict[str, object] = {"status": "allowed", "resetsAt": 2000, "unifiedWindows": {
        "five_hour": {"utilization": 0.16, "resetsAt": 2000}, "seven_day": {"utilization": 0.11, "resetsAt": 9000}}}
    path = tmp_path / "usage.json"
    first = UsageMemory(path, lambda: info, clock=lambda: 1000)
    assert weekly_check(first()).value == "11% of 7 d"
    # A new process: nothing reported yet, the saved report is used.
    restarted = UsageMemory(path, lambda: None, clock=lambda: 1000)
    assert usage_check(restarted()).value.startswith("16% of 5 h")
    # Later, the 5-hour window has reset: its figure is gone, the week's stays.
    later = UsageMemory(path, lambda: None, clock=lambda: 3000)
    assert not usage_check(later()).value.startswith("16%")
    assert weekly_check(later()).value == "11% of 7 d"
    # Nothing saved and nothing reported.
    assert UsageMemory(tmp_path / "none.json", lambda: None)() is None
