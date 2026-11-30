"""The `ask_gemini` MCP tool: Claude (and its subagents) asking Gemini for a part of a request.

Claude Code starts this over stdio from `data/mcp.json`. Each call is one read-only `agy -p` run (gemini.py)
from the vault, with the code projects readable; the answer comes back as text.

    python -m jarvis.brain.gemini_mcp
    (JARVIS_GEMINI_SETTINGS, JARVIS_GEMINI_WORKDIR and JARVIS_GEMINI_DIRS, os.pathsep separated, set)
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

from mcp.server import MCPServer

from jarvis.brain.gemini import DEFAULT_MODEL, MODELS, GeminiCli

SERVER_NAME: Final = "gemini"
TOOL_NAME: Final = "ask_gemini"
TOOL: Final = f"mcp__{SERVER_NAME}__{TOOL_NAME}"


def server_entry(settings: Path, workdir: Path, dirs: tuple[Path, ...], python: str) -> dict[str, object]:
    """This server's entry in the --mcp-config file."""
    return {"command": python, "args": ["-m", "jarvis.brain.gemini_mcp"], "env": {
        "JARVIS_GEMINI_SETTINGS": str(settings), "JARVIS_GEMINI_WORKDIR": str(workdir),
        "JARVIS_GEMINI_DIRS": os.pathsep.join(str(d) for d in dirs),
    }}


def cli_from_env() -> GeminiCli:
    dirs = tuple(Path(d) for d in os.environ.get("JARVIS_GEMINI_DIRS", "").split(os.pathsep) if d)
    return GeminiCli(Path(os.environ.get("JARVIS_GEMINI_SETTINGS", "")),
                     Path(os.environ.get("JARVIS_GEMINI_WORKDIR", ".")), dirs)


def answer(cli: GeminiCli, question: str, model: str) -> str:
    if model not in MODELS:
        return f"Unknown Gemini model {model!r}: use pro or flash."
    result = cli.ask(question, model)
    return result.text if result.ok else f"Gemini could not answer: {result.text}"


def build_server(cli: GeminiCli | None = None) -> MCPServer:
    server = MCPServer(SERVER_NAME)
    gemini = cli or cli_from_env()

    @server.tool(name=TOOL_NAME, structured_output=False)
    def ask_gemini(question: str, model: str = DEFAULT_MODEL) -> str:
        """Ask Google's Gemini a self-contained question and get its answer. model: "pro" (Gemini 4, strong,
        very large context) or "flash" (fast). Gemini can read files in the vault and the code projects: give
        full paths instead of pasting documents. It changes nothing."""
        return answer(gemini, question, model)

    return server


def main() -> None:
    build_server().run("stdio")


if __name__ == "__main__":
    main()
