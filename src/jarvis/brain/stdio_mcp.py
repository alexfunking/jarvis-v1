"""A small MCP server over stdio, standard library only, for the Brain's own tools (approve_mcp, gemini_mcp)
and the MCP servers Jarvis writes (mcps.py): the same `tool` decorator and `run` as `mcp`'s MCPServer.

The `mcp` package (2.x) takes 3 to 4 s to import, and Claude Code waits for every MCP server before the first
turn, so each request paid that. This speaks just what those servers need: initialize, ping, tools/list and
tools/call, newline-delimited JSON-RPC, every answer one text block. Calls run on threads (an approval waits up
to five minutes), and a lock keeps each answer on its own line.
"""

from __future__ import annotations

import inspect
import json
import sys
import threading
import types
import typing
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, Any, Final

PROTOCOL_VERSION: Final = "2025-11-25"
METHOD_NOT_FOUND: Final = -32601
INVALID_PARAMS: Final = -32602
PARSE_ERROR: Final = -32700

ToolFunction = Callable[..., str]

JSON_TYPES: Final[dict[type, str]] = {str: "string", int: "integer", float: "number", bool: "boolean",
                                      dict: "object", list: "array"}


def json_type(annotation: object) -> str | None:
    """The JSON Schema type of a parameter's annotation (`str`, `dict[str, Any]`, `str | None`…)."""
    if isinstance(annotation, types.UnionType) or typing.get_origin(annotation) is typing.Union:
        kinds = [json_type(a) for a in typing.get_args(annotation) if a is not type(None)]
        return kinds[0] if len(kinds) == 1 else None
    base = typing.get_origin(annotation) or annotation
    return JSON_TYPES.get(base) if isinstance(base, type) else None


def input_schema(function: ToolFunction) -> dict[str, object]:
    """Parameters without a default are required; each gets its JSON type when it has a plain one."""
    hints = typing.get_type_hints(function)
    properties: dict[str, object] = {}
    required: list[str] = []
    for name, parameter in inspect.signature(function).parameters.items():
        kind = json_type(hints.get(name, Any))
        properties[name] = {"type": kind} if kind else {}
        if parameter.default is inspect.Parameter.empty:
            required.append(name)
    return {"type": "object", "properties": properties, "required": required}


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    function: ToolFunction

    def listing(self) -> dict[str, object]:
        return {"name": self.name, "description": self.description, "inputSchema": input_schema(self.function)}


class StdioServer:
    def __init__(self, name: str, version: str = "1.0") -> None:
        self.name = name
        self.version = version
        self.tools: dict[str, Tool] = {}
        self._write_lock = threading.Lock()

    def tool(self, name: str | None = None, structured_output: bool = False) -> Callable[[ToolFunction], ToolFunction]:
        """Registers a function as a tool; its docstring is the description. `structured_output` is accepted
        (and ignored: the answer is always one text block) so code written for `mcp`'s MCPServer runs as it is."""
        def register(function: ToolFunction) -> ToolFunction:
            tool_name = name or function.__name__
            self.tools[tool_name] = Tool(tool_name, inspect.cleandoc(function.__doc__ or ""), function)
            return function
        return register

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, object]:
        """A tools/call result: the function's text, or the error as text with isError."""
        tool = self.tools.get(name)
        if tool is None:
            return text_result(f"Unknown tool {name!r}.", error=True)
        try:
            inspect.signature(tool.function).bind(**arguments)
        except TypeError as exc:
            return text_result(f"Wrong arguments for {name}: {exc}", error=True)
        try:
            return text_result(str(tool.function(**arguments)))
        except Exception as exc:  # noqa: BLE001 - a tool's failure is its answer, the server goes on
            return text_result(f"{name} failed: {exc}", error=True)

    def handle(self, message: object) -> dict[str, object] | None:
        """One JSON-RPC message in, its response out (None for a notification)."""
        if not isinstance(message, dict):
            return error_response(None, -32600, "Invalid request")
        ident = message.get("id")
        method = message.get("method")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if ident is None:
            return None  # notifications/initialized, notifications/cancelled…: nothing to answer
        if method == "initialize":
            requested = params.get("protocolVersion")
            return result_response(ident, {
                "protocolVersion": requested if isinstance(requested, str) else PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": self.version},
            })
        if method == "ping":
            return result_response(ident, {})
        if method == "tools/list":
            return result_response(ident, {"tools": [tool.listing() for tool in self.tools.values()]})
        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return error_response(ident, INVALID_PARAMS, "tools/call needs a name and an arguments object")
            return result_response(ident, self.call(name, arguments))
        return error_response(ident, METHOD_NOT_FOUND, f"Method not found: {method}")

    def run(self, transport: str = "stdio", stdin: IO[bytes] | None = None, stdout: IO[bytes] | None = None) -> None:
        """Serves until stdin closes. tools/call runs on its own thread; the rest is answered at once."""
        if transport != "stdio":
            raise ValueError("only stdio is served")
        source = stdin or sys.stdin.buffer
        sink = stdout or sys.stdout.buffer
        workers: list[threading.Thread] = []
        for raw in source:
            if not raw.strip():
                continue
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                self._send(sink, error_response(None, PARSE_ERROR, "Parse error"))
                continue
            if isinstance(message, dict) and message.get("method") == "tools/call" and "id" in message:
                worker = threading.Thread(target=self._answer, args=(sink, message), daemon=True)
                worker.start()
                workers.append(worker)
            else:
                self._answer(sink, message)
        for worker in workers:
            worker.join()

    def _answer(self, sink: IO[bytes], message: object) -> None:
        response = self.handle(message)
        if response is not None:
            self._send(sink, response)

    def _send(self, sink: IO[bytes], response: dict[str, object]) -> None:
        line = json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n"
        with self._write_lock:
            sink.write(line)
            sink.flush()


def text_result(text: str, error: bool = False) -> dict[str, object]:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def result_response(ident: object, result: dict[str, object]) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def error_response(ident: object, code: int, message: str) -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message}}
