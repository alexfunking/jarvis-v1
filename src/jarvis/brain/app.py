"""The Brain API: serves the web interface and the data behind its panels.

It listens on the desktop's Tailscale address only (JARVIS_HOST), so only the user's own devices reach it,
and every /api call needs the bearer token from `.env`. The page itself holds no data and needs no token:
it asks for the token once and keeps it in the browser.

The same server runs as the backup on the laptop (JARVIS_ROLE=backup) on 127.0.0.1, for when the desktop
is off: Claude only, no job-finder data, memory read but never written. The page served there tries the
desktop first (CORS lets it), and when the desktop is back it moves the backup's chats there
(`/api/conversations/import`).

On the desktop a background thread reviews idle chats for memory every few minutes (`review_idle`); the
imported chats are reviewed the same way. Another sends the daily brief of mail and calendar (`brief.py`).
"""

from __future__ import annotations

import secrets
import sys
import threading
import time
from datetime import datetime
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from jarvis.brain import approvals, brief, inbox, mcps, skills, status, sync, tasks, team
from jarvis.brain import artifacts as artifact_store
from jarvis.brain import daily as daily_mod
from jarvis.brain.config import ConfigError, Settings
from jarvis.brain.conversations import ConversationStore, Turn
from jarvis.brain.local import OllamaChat
from jarvis.brain.pairing import PairCodes

ROOT = Path(__file__).resolve().parents[3]
WEB_INDEX = ROOT / "web" / "index.html"

StatusSource = Callable[[], status.Status]
InboxSource = Callable[[], list[inbox.InboxItem]]
AnswerSink = Callable[[str, str], bool]  # (job key, answer name) -> saved


class AnswerRequest(BaseModel):
    key: str
    answer: str


REVIEW_EVERY_SECONDS = 5 * 60
EXTRA_HOST_RETRY_SECONDS = 30
BRIEF_CHECK_SECONDS = 60


def brief_check(daily: brief.DailyBrief, at: str) -> status.Check:
    if not daily.configured:
        return status.Check("Daily brief", False, "not set up")
    last = daily.last
    if last is not None and not last.ok:
        return status.Check("Daily brief", False, "failed; retrying")
    sent = daily.last_day()
    today = time.strftime("%Y-%m-%d")
    return status.Check("Daily brief", True, "sent today" if sent == today else f"at {at}")


def review_check(review: tasks.Review | None) -> status.Check:
    if review is None:
        return status.Check("Memory review", True, "none yet")
    when = time.strftime("%H:%M", time.localtime(review.at))
    plural = "s" if review.chats != 1 else ""
    return status.Check("Memory review", review.ok, f"{when} · {review.chats} chat{plural}")


def sync_check(result: sync.SyncResult | None) -> status.Check:
    if result is None:
        return status.Check("Sync", True, "starting")
    when = time.strftime("%H:%M", time.localtime(result.at))
    if not result.reachable:
        return status.Check("Sync", True, f"{when} · other computer off")
    if not result.ok:
        return status.Check("Sync", False, f"{when} · failed")
    jobs = f" · jobs in {result.jobs_in}, out {result.jobs_out}" if result.jobs_in or result.jobs_out else ""
    return status.Check("Sync", True, f"{when} · chats in {result.pulled}, out {result.pushed}{jobs}")


def live_status(
    settings: Settings, queue: tasks.TaskQueue | None = None, daily: brief.DailyBrief | None = None,
    sync_client: sync.SyncClient | None = None,
) -> StatusSource:
    def sync_checks() -> list[status.Check]:
        return [sync_check(sync_client.last)] if sync_client is not None else []

    if settings.backup:
        return lambda: status.Status(
            checks=[status.Check("Laptop (backup Brain)", True, "online"), status.tailscale_check(), *sync_checks()],
            last_run=None, open_jobs=None, phases=status.roadmap_phases(status.read_text(settings.roadmap_path)),
        )

    def collect() -> status.Status:
        log = status.read_text(settings.jobfinder_dir / "data" / "logs" / "daily.log")
        return status.Status(
            checks=[
                status.Check("Desktop (Brain)", True, "online"),
                status.tailscale_check(),
                status.service_check("SSH", "sshd"),
                status.ollama_check(),
                *([review_check(queue.last_review)] if queue is not None else []),
                *([brief_check(daily, settings.brief_time)] if daily is not None else []),
                *sync_checks(),
            ],
            last_run=status.last_daily_run(log),
            open_jobs=_open_jobs(settings.jobfinder_dir),
            phases=status.roadmap_phases(status.read_text(settings.roadmap_path)),
        )
    return collect


def _open_jobs(jobfinder_dir: Path) -> int | None:
    from jobfinder.storage import JobStore

    db = jobfinder_dir / "data" / "jobs.db"
    if not db.exists():
        return None
    store = JobStore.open(db)
    try:
        return store.count(include_closed=False)
    finally:
        store.close()


class AskRequest(BaseModel):
    prompt: str
    conversation_id: str | None = None


class ImportedTurn(BaseModel):
    role: str = Field(pattern="^(user|jarvis)$")
    text: str = Field(max_length=200_000)
    at: float
    model: str = Field(default="", max_length=20)
    seconds: float | None = None
    ok: bool = True
    team: str = Field(default="", max_length=200)
    artifacts: list[str] = Field(default_factory=list, max_length=50)


class ImportedChat(BaseModel):
    title: str = Field(max_length=200)
    created: float
    messages: list[ImportedTurn] = Field(max_length=400)


class ImportRequest(BaseModel):
    chats: list[ImportedChat] = Field(max_length=50)


class ApprovalAsk(BaseModel):
    """A permission prompt from Claude Code, forwarded by the approval MCP tool."""
    tool_name: str = Field(max_length=200)
    input: dict[str, object]


class ApprovalAnswer(BaseModel):
    approve: bool


class McpProposal(BaseModel):
    name: str = Field(max_length=40)


class DailyClaim(BaseModel):
    task: str = Field(max_length=40)


class DailyDone(BaseModel):
    task: str = Field(max_length=40)
    ok: bool


class PairClaim(BaseModel):
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


def create_app(
    token: str,
    status_source: StatusSource,
    inbox_source: InboxSource,
    answer_sink: AnswerSink,
    task_queue: tasks.TaskQueue,
    role: str = "desktop",
    primary_url: str = "",
    cors_origins: Sequence[str] = (),
    sync_on: bool = False,
    daily: brief.DailyBrief | None = None,
    approval_store: approvals.ApprovalStore | None = None,
    approval_secret: str = "",
    artifacts_dir: Path | None = None,
    daily_tasks: daily_mod.DailyCoordinator | None = None,
    mcp_registry: mcps.McpRegistry | None = None,
) -> FastAPI:
    app = FastAPI(title="Jarvis Brain", docs_url=None, redoc_url=None, openapi_url=None)
    if cors_origins:
        # Lets the backup page on the laptop call this Brain; every /api route still needs the token.
        app.add_middleware(CORSMiddleware, allow_origins=list(cors_origins), allow_methods=["GET", "POST", "DELETE"],
                           allow_headers=["Authorization", "Content-Type"])

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        scheme, _, given = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(given.encode(), token.encode()):
            raise HTTPException(status_code=401, detail="missing or wrong token")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(WEB_INDEX, headers={"Cache-Control": "no-store"})

    # What lets a browser install the page as an app: a name and an icon, no data.
    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest() -> FileResponse:
        return FileResponse(WEB_INDEX.parent / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/icon.svg", include_in_schema=False)
    def icon() -> FileResponse:
        return FileResponse(WEB_INDEX.parent / "icon.svg", media_type="image/svg+xml")

    # Libraries the page uses (KaTeX for equations), kept in the repo so no outside script runs next to the
    # token. Public code, no data: like the page itself it needs no token.
    vendor = WEB_INDEX.parent / "vendor"
    if vendor.is_dir():
        app.mount("/vendor", StaticFiles(directory=vendor), name="vendor")

    # Pairing a phone (pairing.py): a device with the token asks for a one-time code; the phone trades it for
    # the token. The claim is the one /api route without the token: a six-digit code that works once, lives five
    # minutes, and a lock after ten wrong codes.
    pair_codes = PairCodes(token)

    @app.post("/api/pair", dependencies=[Depends(require_token)])
    def new_pair_code() -> dict[str, object]:
        code, seconds = pair_codes.new_code()
        return {"code": code, "expires_in": seconds}

    @app.post("/api/pair/claim")
    def claim_pair_code(request: PairClaim) -> dict[str, str]:
        if pair_codes.locked():
            raise HTTPException(status_code=429, detail="too many wrong codes; try again in 10 minutes")
        claimed = pair_codes.claim(request.code)
        if claimed is None:
            raise HTTPException(status_code=403, detail="wrong or expired code")
        return {"token": claimed}

    @app.get("/api/role", dependencies=[Depends(require_token)])
    def get_role() -> dict[str, object]:
        # With sync on, chats reach the other computer by sync, so the page does not move them itself.
        return {"role": role, "primary": primary_url, "sync": sync_on}

    brief_lock = threading.Lock()

    @app.post("/api/brief", dependencies=[Depends(require_token)])
    def post_brief() -> dict[str, object]:
        """Write and send the daily brief now; it becomes a chat."""
        if daily is None or not daily.configured:
            raise HTTPException(status_code=409, detail="the daily brief is not set up: add mail or a calendar to .env")
        if not brief_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="a brief is being written already")
        try:
            result = daily.run(datetime.now().astimezone())
        finally:
            brief_lock.release()
        return {"ok": result.ok, "conversation_id": result.conversation_id, "mails": result.mails,
                "events": result.events}

    app.state.brief_lock = brief_lock

    @app.get("/api/status", dependencies=[Depends(require_token)])
    def get_status() -> dict[str, object]:
        return status_source().to_json()

    @app.get("/api/inbox", dependencies=[Depends(require_token)])
    def get_inbox() -> list[dict[str, object]]:
        return inbox.to_json(inbox_source())

    @app.post("/api/inbox/answer", dependencies=[Depends(require_token)])
    def post_answer(request: AnswerRequest) -> dict[str, bool]:
        if request.answer not in inbox.ANSWER_NAMES:
            raise HTTPException(status_code=400, detail=f"answer must be one of {sorted(inbox.ANSWER_NAMES)}")
        if not answer_sink(request.key, request.answer):
            raise HTTPException(status_code=404, detail="no such job")
        return {"saved": True}

    @app.post("/api/tasks", dependencies=[Depends(require_token)])
    def post_task(request: AskRequest) -> dict[str, object]:
        prompt = request.prompt.strip()
        problem = tasks.prompt_problem(prompt)
        if problem:
            raise HTTPException(status_code=400, detail=problem)
        task = task_queue.submit(prompt, request.conversation_id)
        if task is None:
            raise HTTPException(status_code=404, detail="no such conversation")
        return task.to_json()

    @app.get("/api/conversations", dependencies=[Depends(require_token)])
    def list_conversations() -> list[dict[str, object]]:
        return [conversation.summary() for conversation in task_queue.conversations.recent()]

    @app.post("/api/conversations/import", dependencies=[Depends(require_token)])
    def import_conversations(request: ImportRequest) -> dict[str, object]:
        """Chats from the backup Brain, added as new chats; the memory review picks them up like any idle chat."""
        if role != "desktop":
            raise HTTPException(status_code=404, detail="only the desktop Brain takes imported chats")
        ids = []
        for chat in request.chats:
            turns = tuple(Turn(**turn.model_dump()) for turn in chat.messages)
            if turns:
                ids.append(task_queue.conversations.add_imported(chat.title, chat.created, turns).id)
        return {"imported": ids}

    @app.get("/api/conversations/{conversation_id}", dependencies=[Depends(require_token)])
    def get_conversation(conversation_id: str) -> dict[str, object]:
        conversation = task_queue.conversations.get(conversation_id)
        if conversation is None:
            raise HTTPException(status_code=404, detail="no such conversation")
        return conversation.to_json()

    @app.delete("/api/conversations/{conversation_id}", dependencies=[Depends(require_token)])
    def delete_conversation(conversation_id: str) -> dict[str, bool]:
        if not task_queue.conversations.delete(conversation_id):
            raise HTTPException(status_code=404, detail="no such conversation")
        return {"deleted": True}

    @app.get("/api/tasks/{task_id}", dependencies=[Depends(require_token)])
    def get_task(task_id: str) -> dict[str, object]:
        task = task_queue.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="no such task")
        return task.to_json()

    # Approvals. The approval tool asks with its own secret (made at each start, never the user's token) and
    # waits; the user answers from the page with the token. Without a store, Jarvis changes nothing.
    def require_approval_secret(authorization: Annotated[str | None, Header()] = None) -> None:
        scheme, _, given = (authorization or "").partition(" ")
        if (not approval_secret or scheme.lower() != "bearer"
                or not secrets.compare_digest(given.encode(), approval_secret.encode())):
            raise HTTPException(status_code=401, detail="missing or wrong approval secret")

    def store() -> approvals.ApprovalStore:
        if approval_store is None:
            raise HTTPException(status_code=404, detail="changes are off on this Brain")
        return approval_store

    @app.post("/api/approvals/ask", dependencies=[Depends(require_approval_secret)])
    def ask_approval(request: ApprovalAsk) -> dict[str, object]:
        """Blocks (on a worker thread) until the user answers or the approval expires."""
        return store().ask(request.tool_name, request.input)

    @app.get("/api/approvals", dependencies=[Depends(require_token)])
    def list_approvals() -> list[dict[str, object]]:
        return [] if approval_store is None else [a.to_json() for a in approval_store.pending()]

    @app.post("/api/approvals/{approval_id}", dependencies=[Depends(require_token)])
    def answer_approval(approval_id: str, request: ApprovalAnswer) -> dict[str, object]:
        decided = store().decide(approval_id, request.approve)
        if decided is None:
            raise HTTPException(status_code=404, detail="no such approval")
        return decided.to_json()

    # Jarvis's own MCP servers (mcps.py). The propose tool asks with the approval secret and waits while the user
    # reads the code; only the user's APPROVE (with the token, or a press on Telegram) enables a server.
    @app.post("/api/mcps/propose", dependencies=[Depends(require_approval_secret)])
    def propose_mcp(request: McpProposal) -> dict[str, str]:
        if mcp_registry is None:
            return {"text": "MCP servers are off on this Brain."}
        shown = mcp_registry.approval_text(request.name)
        if isinstance(shown, str):
            return {"text": f"Not proposed: {shown}. Fix it and propose again."}
        summary, detail, digest = shown
        approval = store().open_custom(approvals.PROPOSE_TOOL, summary, detail)
        state = store().wait(approval.id)
        if state == approvals.REJECTED:
            return {"text": "The user rejected this server, so it is not enabled. Ask them what to change."}
        if state != approvals.APPROVED:
            return {"text": "The user did not answer in time, so the server is not enabled. Say so in your answer."}
        result = mcp_registry.activate(request.name, digest)
        if isinstance(result, str):
            return {"text": f"The user approved it, but it was not enabled: {result}. Fix it and propose again."}
        asks = [t for t in result.tools if t not in result.read_tools]
        return {"text": f"Enabled {result.name} from the next request on. Tools: {', '.join(result.tools)}. "
                        f"Without asking: {', '.join(result.read_tools) or 'none'}; "
                        f"asking the user each time: {', '.join(asks) or 'none'}."}

    @app.get("/api/mcps", dependencies=[Depends(require_token)])
    def list_mcps() -> list[dict[str, object]]:
        return [] if mcp_registry is None else [info.to_json() for info in mcp_registry.infos()]

    @app.delete("/api/mcps/{name}", dependencies=[Depends(require_token)])
    def disable_mcp(name: str) -> dict[str, bool]:
        if mcp_registry is None or not mcp_registry.disable(name):
            raise HTTPException(status_code=404, detail="no such enabled MCP server")
        return {"disabled": True}

    # Daily tasks, one run per day across both computers (daily.py): job-finder's daily.cmd asks here first
    # (scripts\jarvis-daily), and reports at the end.
    def coordinator() -> daily_mod.DailyCoordinator:
        if daily_tasks is None:
            raise HTTPException(status_code=404, detail="daily claims are off on this Brain")
        return daily_tasks

    @app.post("/api/daily/claim", dependencies=[Depends(require_token)])
    def claim_daily(request: DailyClaim) -> dict[str, object]:
        try:
            result = coordinator().claim(request.task)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"granted": result.granted, "reason": result.reason}

    @app.post("/api/daily/done", dependencies=[Depends(require_token)])
    def daily_done(request: DailyDone) -> dict[str, bool]:
        return {"recorded": coordinator().done(request.task, request.ok) is not None}

    # Artifacts: the page fetches one with the token and shows it in a sandboxed frame (no access to the page).
    @app.get("/api/artifacts", dependencies=[Depends(require_token)])
    def list_artifacts() -> list[dict[str, object]]:
        return [] if artifacts_dir is None else [a.to_json() for a in artifact_store.list_artifacts(artifacts_dir)]

    @app.get("/api/artifacts/{name}", dependencies=[Depends(require_token)])
    def get_artifact(name: str) -> dict[str, object]:
        found = None if artifacts_dir is None else artifact_store.read_artifact(artifacts_dir, name)
        if found is None:
            raise HTTPException(status_code=404, detail="no such artifact")
        artifact, content = found
        return {**artifact.to_json(), "content": content}

    return app


def _task_queue(settings: Settings, approval_secret: str = "") -> tuple[tasks.TaskQueue, tasks.ClaudeCode]:
    """Claude Code works from the vault when there is one, with the code projects added beside it.
    With an approval secret (the desktop with changes on) it may also change things, each after an approval."""
    from jarvis.brain.approve_mcp import write_config

    projects = ROOT.parent
    vault = settings.vault_dir
    memory = vault / tasks.MEMORY_DIR if vault else None
    data = settings.data_dir
    chats = data / "chats"
    from jarvis.brain import gemini as gemini_mod
    from jarvis.brain import gemini_mcp

    changes = bool(approval_secret) and settings.changes
    # Gemini through Antigravity CLI, read-only, when agy is installed: a tool for Claude and a router choice.
    gemini_cli = gemini_mod.GeminiCli(gemini_mod.write_settings(data / "gemini-settings.json"), vault or projects,
                                      (projects,) if vault else ())
    use_gemini = settings.gemini and gemini_cli.available()
    extra = {gemini_mcp.SERVER_NAME: gemini_mcp.server_entry(gemini_cli.settings, gemini_cli.workdir,
                                                             gemini_cli.extra_dirs, sys.executable)} if use_gemini else {}
    mcp_file = write_config(
        data / "mcp.json", f"http://{settings.host}:{settings.port}/api/approvals/ask",
        approval_secret if changes else "", sys.executable, extra) if changes or use_gemini else None
    approvals_config = mcp_file if changes else None
    # Skills live in the vault (the backup reads the synced copy); each request loads a fresh plugin copy.
    skills_dir = skills.source_dir(vault) if vault is not None else None
    if skills_dir is not None and not settings.backup:
        skills_dir.mkdir(parents=True, exist_ok=True)
    artifacts_dir = artifact_folder(settings)
    if artifacts_dir is not None:
        artifacts_dir.mkdir(parents=True, exist_ok=True)
    agent = tasks.ClaudeCode(
        workdir=vault or projects,
        extra_dirs=(projects, chats) if vault else (chats,),
        instructions=tasks.system_prompt(vault, projects, backup=settings.backup, chats=chats, changes=changes),
        oauth_token=settings.claude_oauth_token,
        memory=memory,
        memory_writable=not settings.backup,
        team_file=team.write_team_file(data / "team.json", extra_tools=(
            *(tasks.WEB_TOOLS if settings.web else ()), *((gemini_mcp.TOOL,) if use_gemini else ()))),
        web=settings.web,
        approvals_config=approvals_config,
        mcp_config=mcp_file if use_gemini else None,
        mcp_tools=(gemini_mcp.TOOL,) if use_gemini else (),
        mcp_instructions=gemini_mod.TOOL_INSTRUCTIONS if use_gemini else "",
        gemini_route=use_gemini,
        # Jarvis's own MCP servers from the vault, in the version approved on this computer (not on the backup).
        mcps=mcps.McpRegistry(vault / mcps.MCPS_DIR, data) if vault is not None and not settings.backup else None,
        mcps_config=data / "mcp-run.json",
        skills_dir=skills_dir,
        skills_plugin=data / "skills-plugin" if skills_dir is not None else None,
        skills_imported=data / "imported-skills",
        artifacts_dir=artifacts_dir,
    )
    local = OllamaChat(settings.local_model, memory) if settings.local_model else None
    chats.mkdir(parents=True, exist_ok=True)
    queue = tasks.TaskQueue(agent, ConversationStore(data / "conversations.json", transcripts=chats,
                                                     origin=settings.origin),  # each computer reviews its own chats
                            log_path=data / "runs.jsonl", local=local, artifacts_dir=artifacts_dir,
                            gemini=gemini_mod.GeminiChat(gemini_cli, memory) if use_gemini else None)
    return queue, agent


def artifact_folder(settings: Settings) -> Path | None:
    """Artifacts are made on the desktop only; the backup writes nothing."""
    return None if settings.backup else settings.data_dir / "artifacts"


def _daily_brief(settings: Settings, queue: tasks.TaskQueue, agent: brief.Completer) -> brief.DailyBrief | None:
    """The brief on the desktop, with whatever of mail, calendars and Telegram is set in .env."""
    if settings.backup:
        return None
    mail = (brief.ImapReader(settings.brief_email_account, settings.brief_email_password, settings.brief_imap_host)
            if settings.brief_email_account and settings.brief_email_password else None)
    calendars = [lambda url=url: brief.fetch_text(url) for url in settings.brief_calendar_urls]
    send = None
    if settings.telegram_token and settings.telegram_chat_id:
        from jobfinder.http import FetchError, UrllibPoster
        from jobfinder.telegram import TelegramBot

        bot = TelegramBot(settings.telegram_token, UrllibPoster(timeout_s=30.0))

        def send_text(text: str) -> None:
            try:
                for chunk in brief.telegram_chunks(text):
                    bot.send_message(settings.telegram_chat_id, chunk)
            except FetchError as exc:
                raise OSError(str(exc)) from exc

        send = send_text
    return brief.DailyBrief(agent, queue.conversations, mail, calendars, send,
                            state_path=settings.data_dir / "brief.json", log=queue.write_log)


def _brief_forever(daily: brief.DailyBrief, at: tuple[int, int], lock: threading.Lock,
                   tasks_today: daily_mod.DailyCoordinator | None = None) -> None:
    """The brief once a day; with the other computer around, only on the one that claims it first."""
    skipped_day = ""
    while True:
        time.sleep(BRIEF_CHECK_SECONDS)
        now = datetime.now().astimezone()
        today = now.date().isoformat()
        if skipped_day == today or not daily.due(now, at) or not lock.acquire(blocking=False):
            continue
        try:
            if tasks_today is not None and not tasks_today.claim("brief").granted:
                skipped_day = today  # the other computer sends it today
                continue
            result = daily.run(now)
            if tasks_today is not None:
                tasks_today.done("brief", result.ok)
        except Exception as exc:  # the thread must outlive one bad morning
            print(f"daily brief failed: {exc}", file=sys.stderr)
        finally:
            lock.release()


def _serve_forever(app: FastAPI, host: str, port: int) -> None:
    """One more listener for the same app. At logon the Tailscale address may not exist yet, so a failed
    bind is tried again every EXTRA_HOST_RETRY_SECONDS while the main listener already serves."""
    import uvicorn

    while True:
        try:
            uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning")).run()
        except (OSError, SystemExit) as exc:  # uvicorn exits when it cannot bind
            print(f"listener on {host}:{port} stopped ({exc!r}); retrying", file=sys.stderr)
        time.sleep(EXTRA_HOST_RETRY_SECONDS)


def _review_forever(queue: tasks.TaskQueue) -> None:
    while True:
        time.sleep(REVIEW_EVERY_SECONDS)
        try:
            queue.review_idle()
        except Exception as exc:  # the thread must outlive one bad review
            print(f"memory review failed: {exc}", file=sys.stderr)


def main() -> int:
    import uvicorn

    try:
        settings = Settings.load(ROOT / ".env")
    except ConfigError as exc:
        print(exc, file=sys.stderr)
        return 2
    approval_secret = secrets.token_urlsafe(32) if settings.changes else ""
    queue, agent = _task_queue(settings, approval_secret)
    if not settings.backup and settings.vault_dir is not None:
        threading.Thread(target=_review_forever, args=(queue,), daemon=True).start()
    daily = _daily_brief(settings, queue, agent)
    # Sync with the other computer: its own listener on the Tailscale address, its own token (sync.py).
    sync_client = None
    markers = daily_mod.DailyMarkers(settings.data_dir / "daily.json", settings.origin)
    if settings.sync:
        jobs = sync.JobFinderData.at(settings.jobfinder_dir) if (settings.jobfinder_dir / "pyproject.toml").exists() \
            else None
        sync_app = sync.build_sync_app(queue.conversations, settings.sync_token, settings.origin, jobs, markers,
                                       queue.run_log)
        threading.Thread(target=_serve_forever, args=(sync_app, settings.sync_host, settings.sync_port),
                         daemon=True).start()
        sync_client = sync.SyncClient(settings.peer_url, settings.sync_token, settings.origin, queue.conversations,
                                      settings.data_dir / "sync-state.json", jobs=jobs, markers=markers,
                                      runs=queue.run_log)
        threading.Thread(target=sync.sync_forever, args=(sync_client,), daemon=True).start()
    tasks_today = daily_mod.DailyCoordinator(markers, sync_client)
    approval_store = approvals.ApprovalStore() if approval_secret else None
    # Telegram (stage T): the desktop reads Jarvis's bot; the laptop only while the desktop is unreachable.
    if settings.jarvis_telegram_token and settings.jarvis_telegram_chat_id:
        from jarvis.brain.telegram_channel import BotApi, TelegramChannel

        def listen() -> bool:
            if settings.origin == "desktop" or sync_client is None:
                return True
            return sync_client.last is not None and not sync_client.last.reachable

        from jarvis.brain import gemini as gemini_mod

        voice_dir = settings.data_dir / "voice"
        hear = (gemini_mod.transcriber(settings.data_dir / "gemini-settings.json", voice_dir)
                if settings.gemini and gemini_mod.find_agy() else None)
        channel = TelegramChannel(BotApi(settings.jarvis_telegram_token), settings.jarvis_telegram_chat_id, queue,
                                  settings.data_dir / "telegram.json", approval_store, listen,
                                  transcriber=hear, voice_dir=voice_dir, mcps=agent.mcps)
        threading.Thread(target=channel.run_forever, daemon=True).start()
    app = create_app(
        settings.token,
        live_status(settings, queue, daily, sync_client),
        (lambda: []) if settings.backup else lambda: inbox.job_matches(settings.jobfinder_dir),
        (lambda key, name: False) if settings.backup else lambda key, name: inbox.answer(settings.jobfinder_dir, key, name),
        queue,
        role=settings.role,
        primary_url=settings.primary_url,
        cors_origins=settings.cors_origins,
        sync_on=settings.sync,
        daily=daily,
        approval_store=approval_store,
        approval_secret=approval_secret,
        artifacts_dir=artifact_folder(settings),
        daily_tasks=tasks_today,
        mcp_registry=agent.mcps,
    )
    if daily is not None and daily.configured:
        threading.Thread(target=_brief_forever, args=(daily, brief.parse_time(settings.brief_time),
                                                       app.state.brief_lock, tasks_today), daemon=True).start()
    for extra in settings.extra_hosts:
        threading.Thread(target=_serve_forever, args=(app, extra, settings.port), daemon=True).start()
    hosts = ", ".join(f"http://{h}:{settings.port}/" for h in (settings.host, *settings.extra_hosts))
    print(f"Jarvis Brain ({settings.role}, origin {settings.origin}) on {hosts}"
          + (f"; sync on {settings.sync_host}:{settings.sync_port} with {settings.peer_url}" if settings.sync else ""))
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
