"""The `approve` MCP tool: Claude Code's permission prompt, answered by the user in the Jarvis interface.

Claude Code starts this over stdio for each Ask Jarvis run (`--mcp-config data/mcp.json`) and calls
`mcp__jarvis__approve` for every change that no rule allows. The tool forwards the request to the Brain,
which holds it until the user approves or rejects it in the HUD, and passes the answer back. Anything that
goes wrong here is a deny, never an allow.

    python -m jarvis.brain.approve_mcp   (JARVIS_APPROVAL_URL and JARVIS_APPROVAL_SECRET in the environment)
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
from mcp.server import MCPServer

from jarvis.brain.approvals import APPROVAL_TIMEOUT_SECONDS, PROPOSE_TOOL_NAME, SERVER_NAME, TOOL_NAME, deny


def forward(url: str, secret: str, tool_name: str, tool_input: dict[str, Any],
            client: httpx.Client | None = None) -> dict[str, object]:
    """Ask the Brain and wait for the user's answer; a deny when the Brain cannot be asked."""
    if not url or not secret:
        return deny("Approvals are not set up, so no change can be made.")
    own = client is None
    http = client or httpx.Client(timeout=APPROVAL_TIMEOUT_SECONDS + 30)
    try:
        response = http.post(url, json={"tool_name": tool_name, "input": tool_input},
                             headers={"Authorization": f"Bearer {secret}"})
        answer = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        answer = None
    finally:
        if own:
            http.close()
    if isinstance(answer, dict) and answer.get("behavior") in ("allow", "deny"):
        return answer
    return deny("The Jarvis interface could not be asked for approval, so this change was not made.")


def propose(url: str, secret: str, name: str, client: httpx.Client | None = None) -> str:
    """Ask the Brain to show the user an MCP server folder and enable it on APPROVE; the outcome as text."""
    if not url or not secret:
        return "MCP servers cannot be proposed here: changes are off on this computer."
    own = client is None
    http = client or httpx.Client(timeout=APPROVAL_TIMEOUT_SECONDS + 90)
    try:
        response = http.post(url, json={"name": name}, headers={"Authorization": f"Bearer {secret}"})
        answer = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        answer = None
    finally:
        if own:
            http.close()
    text = answer.get("text") if isinstance(answer, dict) else None
    if isinstance(text, str):
        return text
    return "The Jarvis Brain could not be asked, so the server was not enabled."


def propose_url(approval_url: str) -> str:
    """The propose route next to the approval route on the same Brain."""
    return approval_url.rsplit("/api/", 1)[0] + "/api/mcps/propose"


def write_config(path: Path, url: str, secret: str, python: str,
                 extra: Mapping[str, dict[str, object]] | None = None) -> Path:
    """The `--mcp-config` file: this server when there is a secret, plus `extra` servers (like Gemini's). It
    holds the approval secret, so it lives in data/."""
    servers: dict[str, object] = {}
    if secret:
        servers[SERVER_NAME] = {
            "command": python, "args": ["-m", "jarvis.brain.approve_mcp"],
            "env": {"JARVIS_APPROVAL_URL": url, "JARVIS_APPROVAL_SECRET": secret,
                    "JARVIS_MCP_PROPOSE_URL": propose_url(url)},
        }
    servers.update(extra or {})
    config = {"mcpServers": servers}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return path


def build_server() -> MCPServer:
    server = MCPServer(SERVER_NAME)
    url = os.environ.get("JARVIS_APPROVAL_URL", "")
    secret = os.environ.get("JARVIS_APPROVAL_SECRET", "")

    # structured_output=False: Claude Code expects the answer as a single text block holding the JSON.
    @server.tool(name=TOOL_NAME, structured_output=False)
    def approve(tool_name: str, input: dict[str, Any], tool_use_id: str | None = None) -> str:
        """Ask the user to approve a change Jarvis wants to make."""
        return json.dumps(forward(url, secret, tool_name, input))

    proposal_url = os.environ.get("JARVIS_MCP_PROPOSE_URL", "")

    @server.tool(name=PROPOSE_TOOL_NAME, structured_output=False)
    def propose_mcp(name: str) -> str:
        """Show the user one of your MCP server folders (02_Projects/Jarvis/MCPs/<name>) and, if they approve,
        enable it from the next request on. Returns what happened and which tools started."""
        return propose(proposal_url, secret, name)

    return server


def main() -> None:
    build_server().run("stdio")


if __name__ == "__main__":
    main()
