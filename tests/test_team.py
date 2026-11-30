"""The subagent team: the `--agents` file, the arguments that enable it, and what a run reports back."""

from __future__ import annotations

import json
from pathlib import Path

from jarvis.brain import tasks, team
from jarvis.brain.conversations import ConversationStore, Turn
from jarvis.brain.tasks import RunResult, TaskQueue

CMD_UNSAFE = set('"&|<>^%!')


def test_team_file_has_one_read_only_member_per_model(tmp_path: Path) -> None:
    path = team.write_team_file(tmp_path / "data" / "team.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert {name: spec["model"] for name, spec in data.items()} == {
        "scout": "haiku", "analyst": "sonnet", "expert": "opus"}
    for spec in data.values():
        assert spec["tools"] == ["Read", "Grep", "Glob"]
        assert spec["description"] and spec["prompt"]


def test_sonnet_and_opus_lead_the_team_and_haiku_does_not() -> None:
    agent = tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c",
                             instructions="You are Jarvis.", team_file=Path("data/team.json"))
    for model in ("sonnet", "opus"):
        args = agent.ask_args("s", False, model)
        assert args[args.index("--tools") + 1] == tasks.MEMORY_TOOLS + ",Agent"
        assert args[args.index("--agents") + 1] == str(Path("data/team.json"))
        assert "Agent(general-purpose)" in args[args.index("--disallowedTools") + 1]
        prompt = args[args.index("--append-system-prompt") + 1]
        assert prompt.startswith("You are Jarvis.") and "expert on opus" in prompt
        assert args[args.index("--allowedTools") + 1] == "Edit(02_Projects/Jarvis/Memory/**)"
    haiku = agent.ask_args("s", True, "haiku")
    assert haiku[haiku.index("--tools") + 1] == tasks.MEMORY_TOOLS
    assert "--agents" not in haiku and "lead a team" not in haiku[haiku.index("--append-system-prompt") + 1]


def test_without_a_team_file_nothing_changes() -> None:
    args = tasks.ClaudeCode(workdir=Path("v"), exe="c").ask_args("s", False, "opus")
    assert args[args.index("--tools") + 1] == tasks.READ_ONLY_TOOLS and "--agents" not in args


def test_team_arguments_are_safe_on_a_cmd_line() -> None:
    args = tasks.ClaudeCode(workdir=Path("v"), exe="c", instructions="x", team_file=Path("t.json")).ask_args(
        "s", False, "opus")
    assert not set("".join(args)) & CMD_UNSAFE


def test_the_run_reports_which_members_worked() -> None:
    line = json.dumps({"result": "ok", "is_error": False,
                       "subagent_stats": {"spawned": 3, "by_type": {"expert": 1, "scout": 2, "analyst": 0}}})
    assert tasks.parse_output(line).team == "scout×2, expert"
    assert tasks.parse_output(json.dumps({"result": "ok"})).team == ""
    assert team.team_summary({"other": 1, "analyst": 1}) == "analyst, other"


def test_the_team_reaches_the_task_the_chat_and_the_log(tmp_path: Path) -> None:
    class Split:
        def route(self, prompt: str, local: bool = False) -> str:
            return "opus"

        def ask(self, prompt: str, session_id: str, resume: bool, model: str) -> RunResult:
            return RunResult("merged", True, model=model, team="scout×2, expert")

        def review(self, prompt: str) -> RunResult:
            return RunResult("nothing", True)

    log = tmp_path / "runs.jsonl"
    queue = TaskQueue(Split(), ConversationStore(), log_path=log)
    task = queue.submit("compare my three projects", start=False)
    assert task is not None
    queue.run(task.id)
    done = queue.get(task.id)
    assert done is not None and done.team == "scout×2, expert" and done.to_json()["team"] == "scout×2, expert"
    reply: Turn = queue.conversations.get(task.conversation_id).turns[-1]  # type: ignore[union-attr]
    assert reply.team == "scout×2, expert"
    entry = json.loads(log.read_text(encoding="utf-8"))
    assert entry["team"] == "scout×2, expert" and "compare" not in json.dumps(entry)
