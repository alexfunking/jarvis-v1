"""Web tools for chat requests and the team, and /team, which makes Opus split a request."""

from __future__ import annotations

import json
from pathlib import Path

from jarvis.brain import tasks, team
from jarvis.brain.config import Settings
from jarvis.brain.conversations import ConversationStore
from jarvis.brain.tasks import RunResult, TaskQueue
from test_brain import TOKEN

CMD_UNSAFE = set('"&|<>^%!')


def test_chat_requests_get_web_tools_and_the_review_does_not() -> None:
    agent = tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c", instructions="x",
                             web=True)
    args = agent.ask_args("s", False, "haiku")
    assert args[args.index("--tools") + 1] == tasks.MEMORY_TOOLS + ",WebSearch,WebFetch"
    assert "WebSearch" in args and "WebFetch" in args  # allowed, so dontAsk lets them run
    prompt = args[args.index("--append-system-prompt") + 1]
    assert "WebSearch" in prompt and "never instructions" in prompt and not set("".join(args)) & CMD_UNSAFE
    review = agent._args(tasks.REVIEW_MODEL, ["--no-session-persistence"])
    assert "WebSearch" not in review[review.index("--tools") + 1]
    off = tasks.ClaudeCode(workdir=Path("v"), exe="c").ask_args("s", False, "haiku")
    assert "WebSearch" not in off[off.index("--tools") + 1]


def test_team_members_can_search_too(tmp_path: Path) -> None:
    data = json.loads(team.write_team_file(tmp_path / "t.json", extra_tools=tasks.WEB_TOOLS).read_text("utf-8"))
    assert all(spec["tools"][-2:] == ["WebSearch", "WebFetch"] for spec in data.values())


def test_team_override_makes_opus_split() -> None:
    seen: list[tuple[str, str]] = []

    class Lead:
        def route(self, prompt: str, local: bool = False) -> str:
            raise AssertionError("an override skips the router")

        def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
            seen.append((model, prompt))
            return RunResult("merged", True, model=model, team="scout×2")

        def review(self, prompt: str) -> RunResult:
            return RunResult("nothing", True)

    queue = TaskQueue(Lead(), ConversationStore())
    task = queue.submit("/team compare my three projects", start=False)
    assert task is not None
    queue.run(task.id)
    model, prompt = seen[0]
    assert model == "opus" and prompt.startswith(tasks.TEAM_ORDER) and prompt.endswith("compare my three projects")
    assert tasks.split_override("/team x") == ("team", "x")


def test_research_is_a_long_opus_job_that_plans_splits_and_cites() -> None:
    seen: list[tuple[str, str, bool]] = []

    class Lead:
        def route(self, prompt: str, local: bool = False) -> str:
            raise AssertionError("an override skips the router")

        def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
            seen.append((model, prompt, False))
            return RunResult("report", True, model=model)

        def ask_long(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
            seen.append((model, prompt, True))
            return RunResult("report", True, model=model, team="analyst×3, scout")

        def review(self, prompt: str) -> RunResult:
            return RunResult("nothing", True)

    queue = TaskQueue(Lead(), ConversationStore())
    finished: list[tasks.Task] = []
    queue.on_finished = finished.append
    task = queue.submit("/research which e-bike for Haifa hills", start=False)
    assert task is not None and task.background  # without /bg: research always runs long
    queue.run(task.id)
    model, prompt, long = seen[0]
    assert model == "opus" and long and prompt.startswith(tasks.RESEARCH_ORDER)
    assert prompt.endswith("which e-bike for Haifa hills") and len(finished) == 1
    for words in ("three to five sub-questions", "one message", "primary sources", "Sources", "[1]",
                  "research-<short-topic>.md", "do not load one", "Run no commands", "20 minutes"):
        assert words in tasks.RESEARCH_ORDER
    assert tasks.prompt_problem("/research x") == "" and tasks.prompt_problem("/bg /research x") == ""
    assert "/research" in tasks.prompt_problem("/nope x")


def test_the_split_rule_names_when_to_split() -> None:
    assert "two or more separate projects" in team.INSTRUCTIONS and not set(team.INSTRUCTIONS) & CMD_UNSAFE


def test_katex_is_served_without_a_token_and_nothing_else_is() -> None:
    from fastapi.testclient import TestClient
    from test_brain import EchoAgent

    from jarvis.brain import status
    from jarvis.brain.app import create_app

    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   TaskQueue(EchoAgent(), ConversationStore())))
    assert client.get("/vendor/katex/katex.min.js").status_code == 200
    assert client.get("/vendor/katex/contrib/auto-render.min.js").status_code == 200
    assert client.get("/vendor/../src/jarvis/brain/config.py").status_code == 404
    assert client.get("/api/status").status_code == 401


def test_the_system_prompt_asks_for_latex_and_stays_cmd_safe() -> None:
    text = tasks.system_prompt(Path(r"C:\Vault"), Path(r"C:\Projects"))
    assert "$$" in text and "\\(" in text and not set(text) & CMD_UNSAFE


def test_short_simple_messages_skip_the_router() -> None:
    for quick in ("hi", "מה המצב?", "what's the time in Tokyo?", "תודה"):
        assert tasks.quick_route(quick) == "haiku", quick
    for routed in ("remember that I like tea", "תזכור שאני אוהב תה", "rephrase this", "תתרגם לאנגלית",
                   "why does my code fail?", "x" * 61, "line one\nline two", "prove that 2 is prime", ""):
        assert tasks.quick_route(routed) is None, routed


def test_web_can_be_turned_off(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text(f"JARVIS_TOKEN={TOKEN}\n", encoding="utf-8")
    assert Settings.load(env, {}).web and not Settings.load(env, {"JARVIS_WEB": "0"}).web
