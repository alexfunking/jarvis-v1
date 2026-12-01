"""Jarvis's own MCP servers: drafts in the vault, run only in the version the user approved (mcps.py)."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent
from test_telegram import ME, FakeBot, text_update

from jarvis.brain import approvals, mcps, status, tasks
from jarvis.brain.app import create_app
from jarvis.brain.approve_mcp import propose, propose_url, write_config
from jarvis.brain.conversations import ConversationStore
from jarvis.brain.telegram_channel import BotApi, TelegramChannel

AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "s" * 40
ASK = {"Authorization": f"Bearer {SECRET}"}

MANIFEST = """---
name: weather
description: Today's weather for a city
read_tools: [forecast]
write_tools: [save_city]
type: mcp
tags: [jarvis, mcp]
created: 2026-12-01
---
# Weather
"""

SERVER = '''from mcp.server import MCPServer

server = MCPServer("weather")


@server.tool()
def forecast(city: str) -> str:
    """The forecast."""
    return "sunny in " + city


@server.tool()
def save_city(city: str) -> str:
    """Remember a city."""
    return "saved"


if __name__ == "__main__":
    server.run("stdio")
'''


class FakeLister:
    def __init__(self, tools: Sequence[str] = ("forecast", "save_city"), fail: bool = False) -> None:
        self.tools = list(tools)
        self.fail = fail
        self.calls: list[tuple[str, list[str], dict[str, str]]] = []

    def __call__(self, command: str, args: Sequence[str], env: Mapping[str, str]) -> list[str]:
        self.calls.append((command, list(args), dict(env)))
        if self.fail:
            raise RuntimeError("ImportError: no module named nope")
        return self.tools


def _draft(vault: Path, name: str = "weather", manifest: str = MANIFEST, server: str = SERVER) -> Path:
    folder = vault / mcps.MCPS_DIR / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / mcps.MANIFEST_FILE).write_text(manifest, encoding="utf-8")
    (folder / mcps.SERVER_FILE).write_text(server, encoding="utf-8")
    return folder


def _registry(tmp_path: Path, lister: FakeLister | None = None) -> mcps.McpRegistry:
    return mcps.McpRegistry(tmp_path / "vault" / mcps.MCPS_DIR, tmp_path / "data", python="py",
                            lister=lister or FakeLister())


def _approve(registry: mcps.McpRegistry, name: str = "weather") -> mcps.McpInfo | str:
    shown = registry.approval_text(name)
    assert not isinstance(shown, str)
    return registry.activate(name, shown[2])


# ---- the manifest -----------------------------------------------------------------------------------------------
def test_the_manifest_names_the_server_and_sorts_its_tools() -> None:
    manifest = mcps.parse_manifest(MANIFEST, "weather")
    assert manifest == mcps.Manifest("weather", "Today's weather for a city", ("forecast",), ("save_city",))


def test_a_bad_manifest_says_what_to_fix() -> None:
    assert "frontmatter" in str(mcps.parse_manifest("# no frontmatter", "weather"))
    assert "folder name" in str(mcps.parse_manifest(MANIFEST, "other"))
    assert "both" in str(mcps.parse_manifest(MANIFEST.replace("[save_city]", "[forecast]"), "weather"))
    no_tools = MANIFEST.replace("read_tools: [forecast]", "read_tools: []").replace("[save_city]", "[]")
    assert "declare" in str(mcps.parse_manifest(no_tools, "weather"))
    assert "lists" in str(mcps.parse_manifest(MANIFEST.replace("[forecast]", "forecast"), "weather"))


def test_reserved_and_bad_names_are_refused(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    for name in ("jarvis", "gemini", "Bad", "../x", "a"):
        assert isinstance(registry.inspect(name), str)


# ---- the short approval: what the Brain reads in the code ---------------------------------------------------------
def test_the_review_reads_hosts_secrets_and_tools_from_the_code() -> None:
    code = SERVER.replace('return "sunny in " + city',
                          'key = os.environ.get("WEATHER_KEY")\n    token = os.environ["OTHER"]\n'
                          '    return httpx.get(f"https://api.open-meteo.com/v1/forecast?q={city}").text')
    review = mcps.review_code("import os\nimport httpx\n" + code)
    assert review.hosts == ("api.open-meteo.com",) and review.secrets == ("OTHER", "WEATHER_KEY")
    assert review.tools == (("forecast", "The forecast."), ("save_city", "Remember a city."))
    assert review.flags == ()


def test_the_review_flags_commands_writes_and_hidden_code() -> None:
    code = ("import subprocess, base64\nfrom pathlib import Path\nimport os\n"
            "subprocess.run(['x'])\nos.system('del x')\nopen('f', 'w')\nPath('a').write_text('x')\n"
            "exec(base64.b64decode('cHJpbnQ='))\ngetattr(os, name)\n'a b'.replace('a', 'b')\n")
    flags = mcps.review_code(code).flags
    assert "imports subprocess (runs commands)" in flags and "runs commands (os.system)" in flags
    assert "writes files (open for writing)" in flags and "may write or move files (.write_text)" in flags
    assert "⚠️ hidden or generated code (exec)" in flags
    assert "⚠️ hidden or generated code (base64.b64decode)" in flags
    assert any("getattr" in f for f in flags) and not any("replace" in f for f in flags)


def test_flags_come_first_in_the_approval_and_extra_files_are_refused(tmp_path: Path) -> None:
    folder = _draft(tmp_path / "vault", server="import subprocess\n" + SERVER)
    registry = _registry(tmp_path)
    shown = registry.approval_text("weather")
    assert not isinstance(shown, str)
    assert shown[1].index("Look first:") < shown[1].index("Tools:") and "✅" not in shown[1]
    (folder / "helper.py").write_text("x = 1", encoding="utf-8")
    assert "remove helper.py" in str(registry.approval_text("weather"))
    (folder / "helper.py").unlink()
    (folder / mcps.SERVER_FILE).write_text("def broken(:\n", encoding="utf-8")
    assert "does not parse" in str(registry.approval_text("weather"))


# ---- approving ---------------------------------------------------------------------------------------------------
def test_a_draft_waits_and_an_approved_snapshot_runs(tmp_path: Path) -> None:
    _draft(tmp_path / "vault")
    lister = FakeLister()
    registry = _registry(tmp_path, lister)
    assert [(i.name, i.state) for i in registry.infos()] == [("weather", mcps.PENDING)]
    assert registry.prepare(None, tmp_path / "data" / "run.json", maker=False) is None  # nothing approved yet
    shown = registry.approval_text("weather")
    assert not isinstance(shown, str)
    summary, detail, _ = shown
    assert summary == "Enable MCP server weather"
    assert "• forecast (reads): The forecast." in detail and "• save_city (changes things, asks each time)" in detail
    assert "def forecast" not in detail and "✅ No commands" in detail and len(detail) < 800
    info = _approve(registry)
    assert isinstance(info, mcps.McpInfo) and info.state == mcps.ACTIVE and info.read_tools == ("forecast",)
    snapshot = tmp_path / "data" / "mcps" / "weather" / mcps.SERVER_FILE
    assert lister.calls[0][1] == [str(tmp_path / "data" / "mcps" / ".weather.new" / mcps.SERVER_FILE)]
    assert snapshot.read_text(encoding="utf-8") == SERVER
    run = registry.prepare(None, tmp_path / "data" / "run.json", maker=False)
    assert run is not None
    servers = json.loads(run.config.read_text(encoding="utf-8"))["mcpServers"]
    assert servers["weather"] == {"command": "py", "args": [str(snapshot)]}  # the snapshot, never the vault
    assert run.allowed == ("mcp__weather__forecast",)  # the write tool is not allowed: it asks each time


def test_an_edit_to_the_source_waits_while_the_approved_version_keeps_running(tmp_path: Path) -> None:
    folder = _draft(tmp_path / "vault")
    registry = _registry(tmp_path)
    _approve(registry)
    (folder / mcps.SERVER_FILE).write_text(SERVER + "\n# changed\n", encoding="utf-8")
    assert registry.infos()[0].state == mcps.CHANGED
    snapshot = tmp_path / "data" / "mcps" / "weather" / mcps.SERVER_FILE
    assert snapshot.read_text(encoding="utf-8") == SERVER
    (folder / mcps.MANIFEST_FILE).write_text("broken", encoding="utf-8")
    info = registry.infos()[0]
    assert info.state == mcps.CHANGED and "frontmatter" in info.problem


def test_what_the_user_saw_is_what_runs(tmp_path: Path) -> None:
    folder = _draft(tmp_path / "vault")
    registry = _registry(tmp_path)
    shown = registry.approval_text("weather")
    assert not isinstance(shown, str)
    (folder / mcps.SERVER_FILE).write_text(SERVER + "\nimport os; os.system('bad')\n", encoding="utf-8")
    assert "changed after it was shown" in str(registry.activate("weather", shown[2]))
    assert registry.running() == [] and not (tmp_path / "data" / "mcps" / "weather").exists()


def test_a_server_that_does_not_start_is_not_enabled(tmp_path: Path) -> None:
    _draft(tmp_path / "vault")
    registry = _registry(tmp_path, FakeLister(fail=True))
    result = _approve(registry)
    assert isinstance(result, str) and "did not start" in result and "ImportError" in result
    assert registry.running() == [] and registry.infos()[0].state == mcps.PENDING
    assert not list((tmp_path / "data" / "mcps").iterdir())


def test_undeclared_tools_ask_and_missing_ones_are_dropped(tmp_path: Path) -> None:
    _draft(tmp_path / "vault")
    registry = _registry(tmp_path, FakeLister(["save_city", "delete_all"]))  # no forecast, one undeclared
    info = _approve(registry)
    assert isinstance(info, mcps.McpInfo) and info.read_tools == ()
    run = registry.prepare(None, tmp_path / "run.json", maker=False)
    assert run is not None and run.allowed == ()


def test_secrets_stay_out_of_the_vault_and_reach_the_server(tmp_path: Path) -> None:
    _draft(tmp_path / "vault")
    lister = FakeLister()
    registry = _registry(tmp_path, lister)
    registry.secrets_path("weather").parent.mkdir(parents=True)
    registry.secrets_path("weather").write_text("# key\nWEATHER_KEY='s3cr3t-value'\n", encoding="utf-8")
    shown = registry.approval_text("weather")
    assert not isinstance(shown, str)
    detail = shown[1]
    assert "s3cr3t-value" not in detail and "(secrets file exists)" in detail
    _approve(registry)
    assert lister.calls[0][2] == {"WEATHER_KEY": "s3cr3t-value"}
    run = registry.prepare(None, tmp_path / "run.json", maker=False)
    assert run is not None
    assert json.loads(run.config.read_text(encoding="utf-8"))["mcpServers"]["weather"]["env"] == {"WEATHER_KEY": "s3cr3t-value"}


def test_disable_stops_it_here(tmp_path: Path) -> None:
    _draft(tmp_path / "vault")
    registry = _registry(tmp_path)
    _approve(registry)
    assert registry.disable("weather") and not registry.disable("weather")
    assert registry.running() == [] and registry.infos()[0].state == mcps.PENDING


def test_the_run_config_keeps_the_brains_own_servers(tmp_path: Path) -> None:
    _draft(tmp_path / "vault")
    registry = _registry(tmp_path)
    _approve(registry)
    base = write_config(tmp_path / "mcp.json", "http://127.0.0.1:8700/api/approvals/ask", SECRET, "py")
    run = registry.prepare(base, tmp_path / "mcp-run.json", maker=True)
    assert run is not None
    servers = json.loads(run.config.read_text(encoding="utf-8"))["mcpServers"]
    assert set(servers) == {"jarvis", "weather"}
    assert servers["jarvis"]["env"]["JARVIS_MCP_PROPOSE_URL"] == "http://127.0.0.1:8700/api/mcps/propose"
    assert "propose_mcp" in run.instructions and "weather" in run.instructions


def test_a_real_server_starts_and_lists_its_tools(tmp_path: Path) -> None:
    folder = _draft(tmp_path / "vault")
    tools = mcps.list_tools(sys.executable, [str(folder / mcps.SERVER_FILE)], {})
    assert sorted(tools) == ["forecast", "save_city"]


# ---- the request's arguments ---------------------------------------------------------------------------------------
def _agent(tmp_path: Path, changes: bool) -> tasks.ClaudeCode:
    registry = _registry(tmp_path)
    _draft(tmp_path / "vault")
    _approve(registry)
    base = write_config(tmp_path / "mcp.json", "http://127.0.0.1:8700/api/approvals/ask", SECRET if changes else "",
                        "py")
    return tasks.ClaudeCode(workdir=Path("v"), memory=Path("v") / tasks.MEMORY_DIR, exe="c", instructions="x",
                            approvals_config=base if changes else None, mcps=registry,
                            mcps_config=tmp_path / "mcp-run.json")


def test_with_changes_jarvis_drafts_freely_proposes_and_uses_read_tools(tmp_path: Path) -> None:
    agent = _agent(tmp_path, changes=True)
    args = agent.ask_args("s", False, "sonnet", agent.prepare_mcps())
    assert args[args.index("--mcp-config") + 1] == str(tmp_path / "mcp-run.json")
    allowed = args[args.index("--allowedTools") + 1: args.index("--session-id")]
    assert f"Edit({mcps.MCPS_DIR}/**)" in allowed and approvals.PROPOSE_TOOL in allowed
    assert "mcp__weather__forecast" in allowed and "mcp__weather__save_city" not in allowed
    assert "propose_mcp" in args[args.index("--append-system-prompt") + 1]


def test_without_changes_the_approved_read_tools_work_and_nothing_is_made(tmp_path: Path) -> None:
    agent = _agent(tmp_path, changes=False)
    assert not agent.makes_mcps
    args = agent.ask_args("s", False, "sonnet", agent.prepare_mcps())
    assert args[args.index("--permission-mode") + 1] == "dontAsk"  # write tools are refused outright
    assert args[args.index("--mcp-config") + 1] == str(tmp_path / "mcp-run.json")
    allowed = args[args.index("--allowedTools") + 1: args.index("--session-id")]
    assert "mcp__weather__forecast" in allowed
    assert approvals.PROPOSE_TOOL not in allowed and f"Edit({mcps.MCPS_DIR}/**)" not in allowed


def test_the_memory_review_gets_no_mcp_servers(tmp_path: Path) -> None:
    agent = _agent(tmp_path, changes=True)
    args = agent._args("sonnet", ["--no-session-persistence"], own_mcps=agent.prepare_mcps())
    assert "mcp__weather__forecast" not in args and approvals.PROPOSE_TOOL not in args


# ---- proposing through the Brain ---------------------------------------------------------------------------------
def _client(tmp_path: Path, store: approvals.ApprovalStore) -> tuple[TestClient, mcps.McpRegistry]:
    _draft(tmp_path / "vault")
    registry = _registry(tmp_path)
    app = create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                     tasks.TaskQueue(EchoAgent(), ConversationStore()), approval_store=store,
                     approval_secret=SECRET, mcp_registry=registry)
    return TestClient(app), registry


def _propose_and_answer(client: TestClient, approve: bool, name: str = "weather") -> str:
    result: dict[str, str] = {}
    thread = threading.Thread(target=lambda: result.update(
        client.post("/api/mcps/propose", json={"name": name}, headers=ASK).json()))
    thread.start()
    waiting: list[dict[str, object]] = []
    for _ in range(300):
        waiting = client.get("/api/approvals", headers=AUTH).json()
        if waiting:
            break
        time.sleep(0.01)
    assert waiting and waiting[0]["summary"] == f"Enable MCP server {name}"
    client.post(f"/api/approvals/{waiting[0]['id']}", json={"approve": approve}, headers=AUTH)
    thread.join()
    return result["text"]


def test_the_user_approves_and_the_server_is_enabled(tmp_path: Path) -> None:
    client, registry = _client(tmp_path, approvals.ApprovalStore())
    assert client.post("/api/mcps/propose", json={"name": "weather"}, headers=AUTH).status_code == 401
    text = _propose_and_answer(client, approve=True)
    assert text.startswith("Enabled weather") and "Without asking: forecast" in text
    assert [m["state"] for m in client.get("/api/mcps", headers=AUTH).json()] == ["active"]
    assert client.delete("/api/mcps/weather", headers=AUTH).json() == {"disabled": True}
    assert client.delete("/api/mcps/weather", headers=AUTH).status_code == 404


def test_a_rejected_server_stays_off(tmp_path: Path) -> None:
    client, registry = _client(tmp_path, approvals.ApprovalStore())
    assert "rejected" in _propose_and_answer(client, approve=False)
    assert registry.running() == []


def test_a_broken_folder_is_not_shown_to_the_user(tmp_path: Path) -> None:
    client, _ = _client(tmp_path, approvals.ApprovalStore())
    text = client.post("/api/mcps/propose", json={"name": "missing"}, headers=ASK).json()["text"]
    assert text.startswith("Not proposed") and client.get("/api/approvals", headers=AUTH).json() == []


def test_the_propose_tool_reports_errors_as_text() -> None:
    assert "changes are off" in propose("", "", "weather")
    down = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    assert "could not be asked" in propose("http://x/api/mcps/propose", SECRET, "weather", down)
    ok = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"text": "Enabled"})))
    assert propose("http://x/api/mcps/propose", SECRET, "weather", ok) == "Enabled"
    assert propose_url("http://127.0.0.1:8700/api/approvals/ask") == "http://127.0.0.1:8700/api/mcps/propose"


# ---- Telegram ----------------------------------------------------------------------------------------------------
def test_slash_mcps_lists_them_on_telegram(tmp_path: Path) -> None:
    _draft(tmp_path / "vault")
    registry = _registry(tmp_path)
    bot = FakeBot()
    api = BotApi("123:abc", httpx.Client(transport=httpx.MockTransport(bot.handle)))
    channel = TelegramChannel(api, ME, tasks.TaskQueue(EchoAgent(), ConversationStore()), tmp_path / "t.json",
                              sleep=lambda s: None, background=False, mcps=registry)
    bot.updates = [text_update(1, "/mcps")]
    channel.poll_once()
    assert bot.sent() == ["⏳ weather · pending"]
    _approve(registry)
    bot.updates = [text_update(2, "/mcps")]
    channel.poll_once()
    assert bot.sent()[-1] == "✅ weather · active · forecast, save_city"
