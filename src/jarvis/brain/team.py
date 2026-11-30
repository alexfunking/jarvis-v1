"""Jarvis's team: subagents that the main model can split a complex request among, each on its own model.

The main model (chosen per request by the router) decides whether a request is worth splitting. For one
with independent parts it starts two to four subagents in parallel through Claude Code's Agent tool and
picks for each part the cheapest member that can do it well. The team is passed to `claude -p` as a JSON
file (`--agents <file>`), so no JSON ever goes on a command line.

Subagents only read: everything Jarvis changes goes through the main model, where the permission rules
apply. Claude Code's own agents (general-purpose, Explore, Plan and the rest) are denied, so every
subagent runs on a model chosen here.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final


@dataclass(frozen=True, slots=True)
class Member:
    name: str
    model: str
    description: str  # what the main model reads when it chooses a member
    prompt: str


READ_TOOLS: Final = ("Read", "Grep", "Glob")
MAX_PARALLEL: Final = 4

_SHARED = (
    "You are part of Jarvis, the user's personal assistant. The main Jarvis gave you one part of a larger "
    "request; do only that part. You can read files but you change nothing. Return a compact report the "
    "main Jarvis can merge: the facts or result first, then the file or note names you used. No greetings, "
    "and do not ask questions back: if something is missing, say what and continue with what you have."
)

TEAM: Final = (
    Member(
        "scout", "haiku",
        "Fast and cheap. Finding files or notes, quick web searches, collecting facts from a few files or "
        "pages, listing or counting things, checking whether something exists, short lookups.",
        _SHARED + " Be quick: open only the files you need.",
    ),
    Member(
        "analyst", "sonnet",
        "Most real work. Reading and summarizing several notes or files, comparing options, writing, "
        "explaining code, ordinary planning and code questions.",
        _SHARED,
    ),
    Member(
        "expert", "opus",
        "The strongest and slowest. Hard reasoning only: math and proofs, deep design or architecture "
        "decisions, tricky debugging, long multi-step analysis where a mistake is costly.",
        _SHARED + " Think the problem through before answering, and state any assumption you made.",
    ),
)

# Claude Code's own agents, which would run on the main model or their own defaults.
BUILTIN_AGENTS: Final = ("general-purpose", "Explore", "Plan", "statusline-setup", "claude-code-guide")

INSTRUCTIONS: Final = (
    "You lead a team of subagents, started with the Agent tool: "
    + "; ".join(f"{m.name} on {m.model}: {m.description}" for m in TEAM)
    + f" Split a request among two to {MAX_PARALLEL} subagents, started in one message so they run in "
    "parallel, when it covers two or more separate projects, sources, people or questions that each need "
    "their own reading or searching, or when it needs more than about five files or pages read. Do it "
    "yourself when one or two lookups answer it. Give each part to the cheapest member that does it "
    "well, and give each one a self-contained brief, since they do not see this chat. Then check and merge "
    "their reports into one answer. Use only these members, never other agent types. Subagents only read: "
    "any change the user asked for you make yourself."
)


def team_json(team: tuple[Member, ...] = TEAM, extra_tools: tuple[str, ...] = ()) -> dict[str, dict[str, object]]:
    """The `--agents` file: {name: {description, prompt, model, tools}}. `extra_tools` are read-only MCP tools
    the members may use too, like ask_gemini."""
    return {
        m.name: {"description": m.description, "prompt": m.prompt, "model": m.model,
                 "tools": [*READ_TOOLS, *extra_tools]}
        for m in team
    }


def write_team_file(path: Path, team: tuple[Member, ...] = TEAM, extra_tools: tuple[str, ...] = ()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(team_json(team, extra_tools), indent=2), encoding="utf-8")
    return path


def deny_builtin_agents() -> list[str]:
    return [f"Agent({name})" for name in BUILTIN_AGENTS]


def team_summary(by_type: Mapping[str, object]) -> str:
    """`{"scout": 2, "expert": 1}` -> "scout×2, expert"; members in team order, others after them."""
    order = [m.name for m in TEAM]
    counts = {name: n for name, n in by_type.items() if isinstance(n, int) and n > 0}
    names = sorted(counts, key=lambda name: (order.index(name) if name in order else len(order), name))
    return ", ".join(name if counts[name] == 1 else f"{name}×{counts[name]}" for name in names)
