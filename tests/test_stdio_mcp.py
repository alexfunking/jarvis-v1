"""The standard-library MCP server (stdio_mcp.py): the handshake, the tool list with its schemas, calls and their
errors, and a whole stdio session with a slow call answered after a quick one."""

from __future__ import annotations

import io
import json
import threading
from typing import Any

from jarvis.brain import approve_mcp, gemini_mcp
from jarvis.brain.stdio_mcp import StdioServer


def server() -> StdioServer:
    srv = StdioServer("demo")

    @srv.tool(name="echo", structured_output=False)
    def echo(text: str, times: int = 1, extra: dict[str, Any] | None = None) -> str:
        """Say it back.

        Several times if asked."""
        return text * times

    @srv.tool()
    def boom() -> str:
        """Always fails."""
        raise RuntimeError("no luck")

    return srv


def test_initialize_echoes_the_clients_protocol_version() -> None:
    reply = server().handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                             "params": {"protocolVersion": "2025-06-18", "capabilities": {}}})
    assert reply is not None and reply["id"] == 1
    result = reply["result"]
    assert result == {"protocolVersion": "2025-06-18", "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "demo", "version": "1.0"}}
    assert server().handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_tools_are_listed_with_schemas_from_their_signatures() -> None:
    reply = server().handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert reply is not None
    tools = {t["name"]: t for t in reply["result"]["tools"]}  # type: ignore[index]
    assert tools["echo"]["description"] == "Say it back.\n\nSeveral times if asked."
    assert tools["echo"]["inputSchema"] == {"type": "object", "required": ["text"], "properties": {
        "text": {"type": "string"}, "times": {"type": "integer"}, "extra": {"type": "object"}}}
    assert tools["boom"]["inputSchema"] == {"type": "object", "properties": {}, "required": []}


def test_calls_answer_one_text_block_and_errors_are_answers_too() -> None:
    srv = server()

    def call(name: str, arguments: object) -> dict[str, Any]:
        reply = srv.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                            "params": {"name": name, "arguments": arguments}})
        assert reply is not None
        return reply.get("result", reply)  # type: ignore[return-value]

    assert call("echo", {"text": "ab", "times": 2}) == {"content": [{"type": "text", "text": "abab"}],
                                                        "isError": False}
    assert call("boom", {})["isError"] is True and "no luck" in call("boom", {})["content"][0]["text"]
    assert call("echo", {"nope": 1})["isError"] is True
    assert call("missing", {})["content"][0]["text"] == "Unknown tool 'missing'."
    assert call("echo", "not an object")["error"]["code"] == -32602
    unknown = srv.handle({"jsonrpc": "2.0", "id": 4, "method": "resources/list"})
    assert unknown is not None and unknown["error"]["code"] == -32601  # type: ignore[index]
    assert srv.handle({"jsonrpc": "2.0", "id": 5, "method": "ping"}) == {"jsonrpc": "2.0", "id": 5, "result": {}}


def test_a_stdio_session_answers_a_quick_call_while_a_slow_one_waits() -> None:
    srv = StdioServer("demo")
    release = threading.Event()

    @srv.tool()
    def slow() -> str:
        """Waits, like an approval."""
        release.wait(5)
        return "approved"

    @srv.tool()
    def quick() -> str:
        """Answers at once."""
        release.set()  # only answered while slow is still running, else slow would time out
        return "done"

    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "slow", "arguments": {}}},
             {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "quick"}}]
    stdin = io.BytesIO(b"\n".join(json.dumps(m).encode() for m in lines) + b"\n\nnot json\n")
    stdout = io.BytesIO()
    srv.run("stdio", stdin, stdout)
    replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
    by_id = {r["id"]: r for r in replies}
    assert by_id[1]["result"]["protocolVersion"] == "2025-11-25"
    assert by_id[2]["result"]["content"][0]["text"] == "approved"
    assert by_id[3]["result"]["content"][0]["text"] == "done"
    assert by_id[None]["error"]["code"] == -32700
    assert [r["id"] for r in replies].index(3) < [r["id"] for r in replies].index(2)


def test_the_brains_servers_list_their_tools_without_the_mcp_package() -> None:
    names = set(approve_mcp.build_server().tools)
    assert {"approve", "propose_mcp", "schedule", "list_routines", "cancel_routine", "make_file"} <= names
    approve = approve_mcp.build_server().tools["approve"].listing()["inputSchema"]
    assert approve == {"type": "object", "required": ["tool_name", "input"], "properties": {
        "tool_name": {"type": "string"}, "input": {"type": "object"}, "tool_use_id": {"type": "string"}}}
    assert list(gemini_mcp.build_server().tools) == ["ask_gemini"]
