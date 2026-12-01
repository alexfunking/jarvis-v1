"""Jarvis's own MCP servers: tools he writes for himself, which run only in a version the user approved.

Each server is a folder in the vault, `02_Projects/Jarvis/MCPs/<name>/`, holding `server.py` (Python, run with
the Brain's own interpreter, so the standard library, httpx and mcp are there) and `mcp.md`, a vault note whose
frontmatter names the server, says what it is for and sorts its tools into `read_tools` (they only look things
up) and `write_tools` (they change something outside: send, write, pay). Jarvis writes these folders without an
approval, like his skills: a draft runs nowhere.

To use one, Jarvis calls `propose_mcp(name)` on the Brain's own MCP server (`approve_mcp.py`). The user sees the
manifest and the code as an approval, in the HUD or on Telegram. On APPROVE the Brain checks the folder did not
change since it was shown, copies it to `data/mcps/<name>` (the snapshot), starts that copy once and lists its
tools. Requests then run the snapshot, never the vault folder, so an edit to the source runs nowhere until it is
approved in turn; until then the last approved version keeps working. Approvals are kept per computer
(`data/mcp-approved.json`, not synced): a server made on one computer waits for an approval on the other.

At each request the Brain writes a fresh `--mcp-config` with the approved servers next to its own. Declared read
tools are allowed without asking; write tools, and any tool the manifest did not declare, become permission
prompts and so wait for the user each time (and are refused where changes are off).

Secrets never go in the vault: `data/mcp-secrets/<name>.env` (KEY=value lines, filled by the user) is passed to
that server's environment.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

MCPS_DIR: Final = "02_Projects/Jarvis/MCPs"  # inside the vault: the source Jarvis and the user edit
SERVER_FILE: Final = "server.py"
MANIFEST_FILE: Final = "mcp.md"
NAME_RE: Final = re.compile(r"^[a-z][a-z0-9-]{1,30}$")
TOOL_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
RESERVED: Final = frozenset({"jarvis", "gemini"})  # the Brain's own servers
MAX_FOLDER_BYTES: Final = 200_000
SKIP_PARTS: Final = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache"})
CHECK_SECONDS: Final = 30.0

ACTIVE: Final = "active"  # an approved version runs, and it is the current source
CHANGED: Final = "changed"  # an approved version runs, but the source changed since; the change waits
PENDING: Final = "pending"  # never approved on this computer
INVALID: Final = "invalid"  # the folder is not a valid server yet

INSTRUCTIONS: Final = (
    f"Your own MCP servers: you can make tools for yourself as MCP servers, in the vault folder {MCPS_DIR}, one "
    f"folder per server with {SERVER_FILE} and {MANIFEST_FILE}; you may write there without asking. Before making "
    "or changing one, use the mcp-maker skill. A server runs only after the user approves it: when it is ready, "
    "call the propose_mcp tool with its folder name, which shows the user the code and waits for the answer, then "
    "reports which tools started. Approved servers load from the next request on. Never put secrets in the vault; "
    "a server reads them from its environment, which the user fills in data/mcp-secrets/<name>.env."
)


@dataclass(frozen=True, slots=True)
class Manifest:
    name: str
    description: str
    read_tools: tuple[str, ...]
    write_tools: tuple[str, ...]


def _frontmatter(text: str) -> dict[str, str]:
    """The simple `key: value` lines of a YAML frontmatter block (lists as `[a, b]`)."""
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return {}
    head = text[4:].split("\n---", 1)[0]
    values: dict[str, str] = {}
    for line in head.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() and not key.startswith((" ", "\t", "-")):
            values[key.strip()] = value.strip()
    return values


def _tool_list(value: str) -> tuple[str, ...] | None:
    value = value.strip()
    if not value or value == "[]":
        return ()
    if not (value.startswith("[") and value.endswith("]")):
        return None
    names = tuple(n.strip().strip("'\"") for n in value[1:-1].split(",") if n.strip())
    return names if all(TOOL_RE.match(n) for n in names) else None


def parse_manifest(text: str, folder_name: str) -> Manifest | str:
    """The manifest, or what is wrong with it (said so Jarvis can fix it)."""
    meta = _frontmatter(text)
    if not meta:
        return f"{MANIFEST_FILE} must start with YAML frontmatter"
    if meta.get("name", "").strip("'\"") != folder_name:
        return f"the name in {MANIFEST_FILE} must be the folder name, {folder_name}"
    description = meta.get("description", "").strip("'\"")
    if not description:
        return f"{MANIFEST_FILE} needs a one-line description"
    read = _tool_list(meta.get("read_tools", ""))
    write = _tool_list(meta.get("write_tools", ""))
    if read is None or write is None:
        return "read_tools and write_tools must be lists of tool names, like [search, get_item]"
    if not read and not write:
        return "declare the server's tools in read_tools or write_tools"
    if set(read) & set(write):
        return "a tool cannot be in both read_tools and write_tools"
    return Manifest(folder_name, description, read, write)


def _files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*")
                  if p.is_file() and not SKIP_PARTS.intersection(p.relative_to(folder).parts))


def folder_hash(folder: Path) -> str:
    """One hash of every file's path and bytes: any change to the folder changes it."""
    digest = hashlib.sha256()
    for path in _files(folder):
        digest.update(path.relative_to(folder).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes() + b"\0")
    return digest.hexdigest()


RISKY_MODULES: Final = {
    "subprocess": "runs commands", "socket": "opens raw network connections", "ctypes": "calls native code",
    "multiprocessing": "starts processes", "pickle": "loads pickled objects", "marshal": "loads compiled code",
    "importlib": "imports code by name", "shutil": "copies or deletes files", "winreg": "edits the registry",
    "smtplib": "sends email", "ftplib": "uses FTP", "telnetlib": "uses telnet", "webbrowser": "opens a browser",
}
HIDDEN_CALLS: Final = frozenset({"eval", "exec", "compile", "__import__"})
COMMAND_CALLS: Final = frozenset({"os.system", "os.popen", "os.startfile", "os.execv", "os.execl", "os.spawnl",
                                  "os.spawnv"})
DELETE_CALLS: Final = frozenset({"os.remove", "os.unlink", "os.rmdir", "os.removedirs", "shutil.rmtree"})
# Path methods that change files ("replace" is left out: str.replace is everywhere).
WRITE_METHODS: Final = frozenset({"write_text", "write_bytes", "unlink", "rmdir", "mkdir", "rename", "touch"})
URL_RE: Final = re.compile(r"(?:https?|wss?)://([A-Za-z0-9.-]+)")


@dataclass(frozen=True, slots=True)
class CodeReview:
    """What the Brain reads in server.py itself, so the approval does not depend on Jarvis describing his code."""
    lines: int
    tools: tuple[tuple[str, str], ...]  # (tool name, first docstring line), from @<server>.tool() functions
    hosts: tuple[str, ...]  # hosts in URLs written in the code
    secrets: tuple[str, ...]  # environment variables it reads
    flags: tuple[str, ...]  # what deserves a look: commands, file writes, hidden code, raw sockets
    syntax_error: str = ""


def _dotted(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def review_code(code: str) -> CodeReview:
    lines = len(code.splitlines())
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return CodeReview(lines, (), (), (), ("⚠️ the code does not parse",), f"line {exc.lineno}: {exc.msg}")
    flags: list[str] = []
    hosts: set[str] = set()
    env: set[str] = set()
    tools: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
            for name in names:
                why = RISKY_MODULES.get(name.split(".")[0])
                if why:
                    flags.append(f"imports {name.split('.')[0]} ({why})")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            hosts.update(h.lower() for h in URL_RE.findall(node.value))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if any(_dotted(d.func if isinstance(d, ast.Call) else d).endswith(".tool") for d in node.decorator_list):
                doc = (ast.get_docstring(node) or "").strip().splitlines()
                tools.append((node.name, doc[0] if doc else ""))
        elif isinstance(node, ast.Subscript) and _dotted(node.value) == "os.environ":
            if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str):
                env.add(node.slice.value)
        elif isinstance(node, ast.Call):
            name = _dotted(node.func)
            first = node.args[0] if node.args else None
            if name in ("os.environ.get", "os.getenv") and isinstance(first, ast.Constant) \
                    and isinstance(first.value, str):
                env.add(first.value)
            elif name in HIDDEN_CALLS or name.endswith(("b64decode", "a85decode", "b85decode")):
                flags.append(f"⚠️ hidden or generated code ({name})")
            elif name in COMMAND_CALLS:
                flags.append(f"runs commands ({name})")
            elif name in DELETE_CALLS:
                flags.append(f"deletes files ({name})")
            elif name == "open" and len(node.args) > 1 and isinstance(node.args[1], ast.Constant) \
                    and any(m in str(node.args[1].value) for m in "wax+"):
                flags.append("writes files (open for writing)")
            elif name in ("getattr", "setattr") and len(node.args) > 1 and not isinstance(node.args[1], ast.Constant):
                flags.append(f"⚠️ hidden or generated code ({name} with a computed name)")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in WRITE_METHODS:
                flags.append(f"may write or move files (.{node.func.attr})")
    return CodeReview(lines, tuple(tools), tuple(sorted(hosts)), tuple(sorted(env)),
                      tuple(dict.fromkeys(flags)))


def approval_summary(manifest: Manifest, review: CodeReview, source: str, secrets_file: bool) -> str:
    """The short message the user approves: facts the Brain read from the code, the risky parts first."""
    docs = dict(review.tools)
    lines = [manifest.description, ""]
    if review.flags:
        lines += ["Look first:", *(f"• {flag}" for flag in review.flags), ""]
    lines.append("Tools:")
    for tool in (*manifest.read_tools, *manifest.write_tools):
        how = "reads" if tool in manifest.read_tools else "changes things, asks each time"
        lines.append(f"• {tool} ({how})" + (f": {docs[tool]}" if docs.get(tool) else ""))
    for tool in docs:
        if tool not in manifest.read_tools and tool not in manifest.write_tools:
            lines.append(f"• {tool} (not declared, asks each time)")
    lines += [
        f"Connects to: {', '.join(review.hosts) or 'no addresses in the code'}",
        f"Secrets it reads: {', '.join(review.secrets) or 'none'}"
        + (" (secrets file exists)" if secrets_file else ""),
    ]
    if not review.flags:
        lines.append("✅ No commands, file writes or hidden code found")
    lines.append(f"{review.lines} lines · full code: {source}")
    return "\n".join(lines)


def read_secrets(path: Path) -> dict[str, str]:
    """KEY=value lines; comments and blank lines skipped. Missing file: none."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return {}
    values: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        key, sep, value = line.partition("=")
        if sep and key.strip() and not line.startswith("#"):
            values[key.strip()] = value.strip().strip("'\"")
    return values


@dataclass(frozen=True, slots=True)
class Approved:
    hash: str
    approved_at: float
    tools: tuple[str, ...]  # what the snapshot listed when it was checked
    read_tools: tuple[str, ...]  # the approved manifest's read tools


@dataclass(frozen=True, slots=True)
class McpInfo:
    name: str
    state: str
    description: str = ""
    problem: str = ""  # for INVALID: what to fix
    tools: tuple[str, ...] = ()  # tools of the running version
    read_tools: tuple[str, ...] = ()  # of those, the ones allowed without asking

    def to_json(self) -> dict[str, object]:
        return {"name": self.name, "state": self.state, "description": self.description, "problem": self.problem,
                "tools": list(self.tools), "read_tools": list(self.read_tools)}


@dataclass(frozen=True, slots=True)
class RunMcps:
    """What one request gets: the config file to pass, the tools it may use without asking, and the prompt."""
    config: Path
    allowed: tuple[str, ...]
    instructions: str


ToolLister = Callable[[str, Sequence[str], Mapping[str, str]], "list[str]"]


def list_tools(command: str, args: Sequence[str], env: Mapping[str, str]) -> list[str]:
    """Start a stdio MCP server, list its tools and stop it; raises when it does not answer in time."""
    import anyio
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

    async def run() -> list[str]:
        params = StdioServerParameters(command=command, args=list(args), env={**get_default_environment(), **env})
        with anyio.fail_after(CHECK_SECONDS):
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                return [tool.name for tool in (await session.list_tools()).tools]

    return anyio.run(run)


@dataclass
class McpRegistry:
    """The vault's MCP folders, which of them are approved here, and the config each request runs with."""

    source: Path  # vault / MCPS_DIR
    data: Path  # the Brain's data folder: snapshots, approvals, secrets
    python: str = field(default_factory=lambda: sys.executable)
    lister: ToolLister = list_tools
    clock: Callable[[], float] = time.time
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def snapshots(self) -> Path:
        return self.data / "mcps"

    @property
    def approved_path(self) -> Path:
        return self.data / "mcp-approved.json"

    def secrets_path(self, name: str) -> Path:
        return self.data / "mcp-secrets" / f"{name}.env"

    # ---- approvals on this computer --------------------------------------------------------------------------
    def _load(self) -> dict[str, Approved]:
        try:
            raw = json.loads(self.approved_path.read_text(encoding="utf-8"))
            return {name: Approved(str(v["hash"]), float(v["approved_at"]), tuple(v["tools"]), tuple(v["read_tools"]))
                    for name, v in raw.items() if NAME_RE.match(name)}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}

    def _save(self, approved: Mapping[str, Approved]) -> None:
        self.approved_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.approved_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({n: {"hash": a.hash, "approved_at": a.approved_at, "tools": list(a.tools),
                                       "read_tools": list(a.read_tools)} for n, a in approved.items()}, indent=2),
                       encoding="utf-8")
        tmp.replace(self.approved_path)

    # ---- reading the source ---------------------------------------------------------------------------------
    def inspect(self, name: str) -> tuple[Manifest, str, str] | str:
        """(manifest, code, hash) of a source folder ready to propose, or what is wrong with it."""
        if not NAME_RE.match(name) or name in RESERVED:
            return "the name must be lower-case letters, digits and dashes (2 to 31), not jarvis or gemini"
        folder = self.source / name
        if not folder.is_dir():
            return f"there is no folder {MCPS_DIR}/{name}"
        if not (folder / SERVER_FILE).is_file() or not (folder / MANIFEST_FILE).is_file():
            return f"the folder needs {SERVER_FILE} and {MANIFEST_FILE}"
        if sum(p.stat().st_size for p in _files(folder)) > MAX_FOLDER_BYTES:
            return "the folder is too large; keep the server small and put data elsewhere"
        manifest = parse_manifest((folder / MANIFEST_FILE).read_text(encoding="utf-8"), name)
        if isinstance(manifest, str):
            return manifest
        return manifest, (folder / SERVER_FILE).read_text(encoding="utf-8"), folder_hash(folder)

    def infos(self) -> list[McpInfo]:
        approved = self._load()
        names = {p.name for p in self.source.iterdir() if p.is_dir() and NAME_RE.match(p.name)} \
            if self.source.is_dir() else set()
        infos: list[McpInfo] = []
        for name in sorted(names | set(approved)):
            found = self.inspect(name)
            ok = approved.get(name) if (self.snapshots / name / SERVER_FILE).is_file() else None
            if isinstance(found, str):
                if ok is not None:  # the approved copy still runs while the source is broken
                    infos.append(McpInfo(name, CHANGED, problem=found, tools=ok.tools, read_tools=ok.read_tools))
                else:
                    infos.append(McpInfo(name, INVALID, problem=found))
                continue
            manifest, _, digest = found
            if ok is None:
                infos.append(McpInfo(name, PENDING, manifest.description))
            else:
                state = ACTIVE if ok.hash == digest else CHANGED
                infos.append(McpInfo(name, state, manifest.description, tools=ok.tools, read_tools=ok.read_tools))
        return infos

    # ---- proposing and approving ---------------------------------------------------------------------------
    def approval_text(self, name: str) -> tuple[str, str, str] | str:
        """(summary, detail, hash) to show the user, or what is wrong with the folder."""
        found = self.inspect(name)
        if isinstance(found, str):
            return found
        manifest, code, digest = found
        review = review_code(code)
        if review.syntax_error:
            return f"{SERVER_FILE} does not parse ({review.syntax_error})"
        extra = [p.name for p in _files(self.source / name) if p.name not in (SERVER_FILE, MANIFEST_FILE)]
        if extra:
            return f"the folder may hold only {SERVER_FILE} and {MANIFEST_FILE}; remove {', '.join(extra)}"
        text = approval_summary(manifest, review, f"{MCPS_DIR}/{name}/{SERVER_FILE}",
                                self.secrets_path(name).is_file())
        return f"Enable MCP server {name}", text, digest

    def activate(self, name: str, digest: str) -> McpInfo | str:
        """After the user approved `digest`: snapshot, check and record it. A string says why it did not start."""
        with self._lock:
            found = self.inspect(name)
            if isinstance(found, str):
                return found
            manifest, _, now = found
            if now != digest:
                return "the folder changed after it was shown to the user; propose it again"
            staging = self.snapshots / f".{name}.new"
            if staging.exists():
                shutil.rmtree(staging)
            shutil.copytree(self.source / name, staging, ignore=shutil.ignore_patterns(*SKIP_PARTS))
            if folder_hash(staging) != digest:  # changed while copying
                shutil.rmtree(staging)
                return "the folder changed while it was being copied; propose it again"
            try:
                tools = self.lister(self.python, [str(staging / SERVER_FILE)], read_secrets(self.secrets_path(name)))
            except BaseException as exc:  # noqa: BLE001 - a broken server must never take the Brain down
                shutil.rmtree(staging, ignore_errors=True)
                return f"the server did not start or list its tools ({type(exc).__name__}: {str(exc)[:300]})"
            if not tools:
                shutil.rmtree(staging, ignore_errors=True)
                return "the server started but has no tools"
            target = self.snapshots / name
            if target.exists():
                shutil.rmtree(target)
            staging.replace(target)
            approved = self._load()
            read = tuple(t for t in manifest.read_tools if t in tools)
            approved[name] = Approved(digest, self.clock(), tuple(tools), read)
            self._save(approved)
            return McpInfo(name, ACTIVE, manifest.description, tools=tuple(tools), read_tools=read)

    def disable(self, name: str) -> bool:
        """Stop running a server here (the vault folder stays). False when it was not approved."""
        with self._lock:
            approved = self._load()
            if name not in approved:
                return False
            del approved[name]
            self._save(approved)
            shutil.rmtree(self.snapshots / name, ignore_errors=True)
            return True

    # ---- each request ---------------------------------------------------------------------------------------
    def running(self) -> list[tuple[str, Approved]]:
        approved = self._load()
        return [(n, a) for n, a in sorted(approved.items()) if (self.snapshots / n / SERVER_FILE).is_file()]

    def prepare(self, base_config: Path | None, target: Path, maker: bool) -> RunMcps | None:
        """Write `target`: the servers of `base_config` plus the approved snapshots. None when there is nothing
        to add and no maker (the caller keeps its own config then)."""
        running = self.running()
        if not running and not maker:
            return None
        servers: dict[str, object] = {}
        if base_config is not None:
            try:
                servers.update(json.loads(base_config.read_text(encoding="utf-8")).get("mcpServers", {}))
            except (OSError, ValueError, AttributeError):
                pass
        allowed: list[str] = []
        described: list[str] = []
        for name, ok in running:
            entry: dict[str, object] = {"command": self.python, "args": [str(self.snapshots / name / SERVER_FILE)]}
            env = read_secrets(self.secrets_path(name))
            if env:
                entry["env"] = env
            servers[name] = entry
            allowed += [f"mcp__{name}__{tool}" for tool in ok.read_tools]
            described.append(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps({"mcpServers": servers}, indent=2), encoding="utf-8")
        tmp.replace(target)
        parts = [INSTRUCTIONS] if maker else []
        if described:
            parts.append("Your approved MCP servers loaded now: " + ", ".join(described) + ". Their write tools "
                         "ask the user each time.")
        return RunMcps(target, tuple(allowed), " ".join(parts))


def summary_lines(infos: Sequence[McpInfo]) -> list[str]:
    """One line per server, for Telegram's /mcps."""
    if not infos:
        return ["No MCP servers yet. Ask me to make one."]
    marks = {ACTIVE: "✅", CHANGED: "🟡", PENDING: "⏳", INVALID: "⚠️"}
    lines = []
    for info in infos:
        line = f"{marks.get(info.state, '•')} {info.name} · {info.state}"
        if info.tools:
            line += f" · {', '.join(info.tools)}"
        if info.problem:
            line += f" · {info.problem}"
        lines.append(line)
    return lines
