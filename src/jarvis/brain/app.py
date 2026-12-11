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

import base64
import binascii
import json
import os
import secrets
import sys
import threading
import time
from datetime import datetime
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from jarvis.brain import app_update as app_update_mod
from jarvis.brain import power as power_mod
from jarvis.brain import push as push_mod
from jarvis.brain import vault_sync as vault_sync_mod
from jarvis.brain import autopilot as autopilot_mod
from jarvis.brain.secret_intake import SecretInbox
from jarvis.brain import (approvals, brief, inbox, limits, mcps, skills, status, sync, tasks, team, updater, uploads,
                          watchdog)
from jarvis.brain import artifacts as artifact_store
from jarvis.brain import browser as browser_mod
from jarvis.brain import daily as daily_mod
from jarvis.brain import documents as documents_mod
from jarvis.brain import routines as routines_mod
from jarvis.brain import ears as ears_mod
from jarvis.brain import tts as tts_mod
from jarvis.brain import workspace as workspace_mod
from jarvis.brain.config import ConfigError, Settings
from jarvis.brain.conversations import ConversationStore, Turn
from jarvis.brain.gemini import QuotaBucket
from jarvis.brain.local import OllamaChat
from jarvis.brain.pairing import PairCodes

ROOT = Path(__file__).resolve().parents[3]
WEB_INDEX = ROOT / "web" / "index.html"
PAGES_DIR = ROOT / "web" / "pages"  # live pages kept in the repo (artifacts.py): the study plan

StatusSource = Callable[[], status.Status]
InboxSource = Callable[[], list[inbox.InboxItem]]
AnswerSink = Callable[[str, str], bool]  # (job key, answer name) -> saved


class AnswerRequest(BaseModel):
    key: str
    answer: str


REVIEW_EVERY_SECONDS = 5 * 60
MAX_VOICE_B64 = 16_000_000  # about 12 MB of audio: over 6 minutes of 16 kHz mono WAV
VOICE_SUFFIXES = {"audio/wav": ".wav", "audio/x-wav": ".wav", "audio/ogg": ".ogg", "audio/webm": ".webm",
                  "audio/mpeg": ".mp3"}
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


def usage_check(info: dict[str, object] | None) -> status.Check:
    """Claude's 5-hour window, from the last run's rate-limit event: "14% · resets 15:30"."""
    if not info:
        return status.Check("Claude usage", True, "after the next request")
    windows = info.get("unifiedWindows")
    five = windows.get("five_hour") if isinstance(windows, dict) else None
    used = five.get("utilization") if isinstance(five, dict) else info.get("utilization")
    resets = info.get("resetsAt")
    parts = []
    if isinstance(used, (int, float)):
        parts.append(f"{round(used * 100)}% of 5 h")
    if isinstance(resets, (int, float)):
        parts.append("resets " + time.strftime("%H:%M", time.localtime(resets)))
    ok = info.get("status") == "allowed" and not (isinstance(used, (int, float)) and used >= 0.9)
    return status.Check("Claude usage", ok, " · ".join(parts) or str(info.get("status", "?")))


class UsageMemory:
    """Claude's last usage report, kept in a file so a restart does not lose it.

    A window whose own reset time has passed no longer says anything about now, so it is dropped: its row
    shows a dash until the next request reports it again.
    """

    def __init__(self, path: Path, latest: Callable[[], dict[str, object] | None],
                 clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._latest = latest
        self._clock = clock
        self._saved: dict[str, object] | None = None

    def __call__(self) -> dict[str, object] | None:
        info = self._latest()
        if info is not None:
            if info != self._saved:
                self._saved = info
                try:
                    self._path.write_text(json.dumps(info), encoding="utf-8")
                except OSError:
                    pass
        else:
            info = self._saved or self._load()
        return self._without_expired(info) if info else None

    def _load(self) -> dict[str, object] | None:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        self._saved = data if isinstance(data, dict) else None
        return self._saved

    def _without_expired(self, info: dict[str, object]) -> dict[str, object]:
        windows = info.get("unifiedWindows")
        if not isinstance(windows, dict):
            return info
        alive = {
            name: window for name, window in windows.items()
            if not (isinstance(window, dict) and isinstance(window.get("resetsAt"), (int, float))
                    and window["resetsAt"] < self._clock())
        }
        return {**info, "unifiedWindows": alive}


def weekly_check(info: dict[str, object] | None) -> status.Check:
    """Claude's 7-day window, when the last run reported it: "38% of 7 d"."""
    windows = info.get("unifiedWindows") if info else None
    week = windows.get("seven_day") if isinstance(windows, dict) else None
    used = week.get("utilization") if isinstance(week, dict) else None
    if not isinstance(used, (int, float)):
        return status.Check("Claude weekly usage", True, "not reported yet")
    return status.Check("Claude weekly usage", used < 0.9, f"{round(used * 100)}% of 7 d")


def gemini_checks(buckets: Sequence[QuotaBucket]) -> list[status.Check]:
    """The Gemini plan's quota windows from `agy usage`: "10% of 7 d" (used, not remaining); none until read."""
    names = {"five_hour": ("Gemini usage", "5 h"), "weekly": ("Gemini weekly usage", "7 d")}
    checks = []
    for bucket in buckets:
        if bucket.window in names:
            used = 1 - bucket.remaining
            name, span = names[bucket.window]
            checks.append(status.Check(name, used < 0.9, f"{round(used * 100)}% of {span}"))
    return checks


def live_status(
    settings: Settings, queue: tasks.TaskQueue | None = None, daily: brief.DailyBrief | None = None,
    sync_client: sync.SyncClient | None = None,
    vault_syncer: vault_sync_mod.VaultSync | None = None,
    keeper: power_mod.AwakeWhileBusy | None = None,
    pusher: push_mod.Pusher | None = None,
    usage: Callable[[], dict[str, object] | None] | None = None,
    gemini_quota: Callable[[], list[QuotaBucket]] | None = None,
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
                status.Check(f"{settings.origin.capitalize()} (Brain)", True, "online"),
                *([usage_check(usage()), weekly_check(usage())] if usage is not None else []),
                *(gemini_checks(gemini_quota()) if gemini_quota is not None else []),
                status.tailscale_check(),
                status.service_check("SSH", "sshd"),
                status.ollama_check(),
                *([review_check(queue.last_review)] if queue is not None else []),
                *([brief_check(daily, settings.brief_time)] if daily is not None else []),
                *sync_checks(),
                *([vault_sync_mod.vault_sync_check(vault_syncer.last)] if vault_syncer is not None else []),
                *([status.Check("Stays awake while working", True, keeper.state())] if keeper is not None else []),
                *([status.Check("Push to phone", *pusher.describe())] if pusher is not None else []),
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
    attachments: list[str] = Field(default_factory=list, max_length=10)  # ids from POST /api/uploads


class CategoryRequest(BaseModel):
    category: str = Field(max_length=60)


class ArtifactData(BaseModel):
    data: dict[str, object]


class VoiceClip(BaseModel):
    data: str = Field(max_length=MAX_VOICE_B64)  # base64 (a data: URL is fine), WAV from the HUD's recorder
    mime: str = Field(default="audio/wav", max_length=60)
    # What the page's end-of-sentence detector measured (levels per chunk, no audio): kept for tuning it.
    levels: list[float] = Field(default_factory=list, max_length=4000)
    debug: dict[str, object] = Field(default_factory=dict)


class SpeakRequest(BaseModel):
    text: str = Field(min_length=1, max_length=1500)


class EarsCommand(BaseModel):
    on: bool | None = None  # the ears on or off (kept in data/ears.json)
    muted: bool | None = None  # the page is speaking: do not wake on Jarvis's own voice
    follow: bool = False  # an answer was just read aloud: the next question needs no wake word


class WorkspaceCommand(BaseModel):
    command: str = Field(max_length=600)
    conversation_id: str | None = None


class UploadRequest(BaseModel):
    name: str = Field(max_length=200)
    data: str = Field(max_length=uploads.MAX_BYTES * 4 // 3 + 8)  # base64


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
    answer: str = Field(default="", max_length=1000)  # a question's chosen option or the user's own words


class QuestionAsk(BaseModel):
    """A strategy question from the ask_user tool (approve_mcp.py)."""
    question: str = Field(min_length=1, max_length=400)
    options: list[str] = Field(default_factory=list, max_length=8)
    context: str = Field(default="", max_length=2000)


class PushRegister(BaseModel):
    """The phone's Firebase token, from the app (so this computer can ping it; see push.py)."""
    token: str = Field(min_length=20, max_length=4096)
    name: str = Field(default="", max_length=60)


class AutopilotSetting(BaseModel):
    on: bool


class MakeFile(BaseModel):
    """From the make_file tool (approve_mcp.py)."""
    source: str = Field(max_length=100)
    format: str = Field(max_length=10)


class BrowserCall(BaseModel):
    """From the browser tools (approve_mcp.py)."""
    action: str = Field(pattern=r"^(open|read|screenshot|click|type|choose|press)$")
    url: str = Field(default="", max_length=2000)
    ref: int | None = Field(default=None, ge=1, le=10_000)
    text: str = Field(default="", max_length=browser_mod.MAX_TYPED)


class SecretPlace(BaseModel):
    """From the place_secret tool (approve_mcp.py)."""
    slot: int = Field(ge=1)
    target: str = Field(max_length=60)
    key: str = Field(max_length=64)


class RoutineCall(BaseModel):
    """From the schedule, list_routines and cancel_routine tools (approve_mcp.py)."""
    action: str = Field(pattern=r"^(add|list|cancel)$")
    kind: str = Field(default="", max_length=10)
    text: str = Field(default="", max_length=routines_mod.MAX_TEXT)
    time: str = Field(default="", max_length=5)
    days: str = Field(default="", max_length=60)
    date: str = Field(default="", max_length=10)
    id: str = Field(default="", max_length=20)


class McpProposal(BaseModel):
    name: str = Field(max_length=40)


class DailyClaim(BaseModel):
    task: str = Field(max_length=40)


class DailyDone(BaseModel):
    task: str = Field(max_length=40)
    ok: bool


class PairClaim(BaseModel):
    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")


def peer_ui_url(peer_url: str, port: int) -> str:
    """The other computer's Brain page address: its sync address with this Brain's port ("" when there is none)."""
    from urllib.parse import urlsplit

    parts = urlsplit(peer_url)
    if not parts.scheme or not parts.hostname:
        return ""
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"{parts.scheme}://{host}:{port}"


def peer_vault_sync(peer_ui: str, token: str, timeout: float = 120.0) -> dict[str, object] | None:
    """One vault round on the other computer's Brain; None when it does not answer or has vault sync off."""
    import httpx

    try:
        response = httpx.post(peer_ui + "/api/vault/sync", headers={"Authorization": "Bearer " + token},
                              json={}, timeout=timeout)
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    last = response.json().get("last")
    return last if isinstance(last, dict) else None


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
    computer: str = "desktop",
    peer_ui_url: str = "",
    daily: brief.DailyBrief | None = None,
    approval_store: approvals.ApprovalStore | None = None,
    approval_secret: str = "",
    artifacts_dir: Path | None = None,
    daily_tasks: daily_mod.DailyCoordinator | None = None,
    mcp_registry: mcps.McpRegistry | None = None,
    routine_store: routines_mod.RoutineStore | None = None,
    secret_inbox: SecretInbox | None = None,
    uploads_dir: Path | None = None,
    vault_dir: Path | None = None,
    transcriber: Callable[[Path], str | None] | None = None,
    voice_dir: Path | None = None,
    speaker: Callable[[str], bytes] | None = None,
    ears: ears_mod.Ears | None = None,
    browser: browser_mod.Browser | None = None,
    beta: bool = False,
    update_peer: Callable[[], dict[str, object] | None] | None = None,
    update_peer_state: Callable[[], dict[str, object] | None] | None = None,
    app_dir: Path | None = None,
    vault_syncer: vault_sync_mod.VaultSync | None = None,
    pusher: push_mod.Pusher | None = None,
) -> FastAPI:
    app = FastAPI(title="Jarvis Brain", docs_url=None, redoc_url=None, openapi_url=None)
    if cors_origins:
        # Lets the backup page on the laptop call this Brain; every /api route still needs the token.
        app.add_middleware(CORSMiddleware, allow_origins=list(cors_origins), allow_methods=["GET", "POST", "PUT", "DELETE"],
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
        # `computer` is the one this Brain runs on; `peer_ui` is the other computer's Brain, which the HUD can pin.
        return {"role": role, "primary": primary_url, "sync": sync_on, "beta": beta,
                "computer": computer, "peer_ui": peer_ui_url}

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
        files = []
        for upload_id in request.attachments:
            found = uploads.resolve(uploads_dir, upload_id) if uploads_dir is not None else None
            if found is None:
                raise HTTPException(status_code=400, detail="an attached file is gone; attach it again")
            files.append(found)
        task = task_queue.submit(prompt + uploads.attach_note(files), request.conversation_id)
        if task is None:
            raise HTTPException(status_code=404, detail="no such conversation")
        return task.to_json()

    @app.post("/api/transcribe", dependencies=[Depends(require_token)])
    def transcribe(clip: VoiceClip) -> dict[str, str]:
        """Speech to text for the app's microphone (WebView2 cannot recognize speech itself): Gemini reads the
        clip, which is deleted right after, as for Telegram's voice messages."""
        if voice_dir is not None and clip.levels:  # the last recording's levels only, for tuning the detector
            voice_dir.mkdir(parents=True, exist_ok=True)
            (voice_dir.parent / "voice-levels.json").write_text(
                json.dumps({"at": time.time(), "levels": clip.levels, **clip.debug}), encoding="utf-8")
        if transcriber is None or voice_dir is None:
            raise HTTPException(status_code=503, detail="speech to text needs Gemini (agy) on this computer")
        suffix = VOICE_SUFFIXES.get(clip.mime.split(";")[0].strip().lower())
        if suffix is None:
            raise HTTPException(status_code=400, detail="send WAV, OGG, WebM or MP3 audio")
        try:
            audio = base64.b64decode(clip.data.split(",", 1)[-1], validate=True)
        except (ValueError, binascii.Error) as exc:
            raise HTTPException(status_code=400, detail="not valid audio data") from exc
        if len(audio) < 1000:
            return {"text": ""}
        voice_dir.mkdir(parents=True, exist_ok=True)
        path = voice_dir / f"mic-{secrets.token_hex(6)}{suffix}"
        try:
            path.write_bytes(audio)
            text = transcriber(path)
        finally:
            path.unlink(missing_ok=True)
        return {"text": (text or "").strip()}

    @app.post("/api/speak", dependencies=[Depends(require_token)])
    def speak(request: SpeakRequest) -> Response:
        """A sentence or two as MP3 in Jarvis's neural voice (tts.py); the page falls back to its own voice."""
        if speaker is None:
            raise HTTPException(status_code=503, detail="neural voices are off here")
        try:
            audio = speaker(request.text)
        except Exception as exc:  # noqa: BLE001 - the page speaks with its own voice instead
            raise HTTPException(status_code=502, detail=f"the voice service failed ({type(exc).__name__})") from exc
        return Response(content=audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/ears/events", dependencies=[Depends(require_token)])
    def ears_events(since: int = -1, wait: float = Query(default=0.0, ge=0, le=25)) -> dict[str, object]:
        """Hands-free voice (ears.py): long-polled by each open window, which keeps the microphone open."""
        if ears is None:
            return {"available": False, "on": False, "state": "off", "events": [], "seq": 0}
        return {"available": True, **ears.poll(since, wait)}

    # The Android app updates itself from here (app_update.py): the newest published build and its file.
    @app.get("/api/app/version", dependencies=[Depends(require_token)])
    def app_version() -> dict[str, object]:
        found = app_update_mod.release(app_dir) if app_dir is not None else None
        return {"available": found is not None, **(found or {})}

    @app.get("/api/app/apk", dependencies=[Depends(require_token)])
    def app_apk() -> FileResponse:
        path = app_update_mod.apk_path(app_dir) if app_dir is not None else None
        if path is None:
            raise HTTPException(status_code=404, detail="no app build is published on this computer")
        return FileResponse(path, media_type="application/vnd.android.package-archive", filename="jarvis.apk",
                            headers={"Cache-Control": "no-store"})

    # Push to the phone (push.py): the app registers its Firebase token here, and this computer pings it when a
    # request starts or stops waiting, so the widget changes at once.
    @app.post("/api/push/register", dependencies=[Depends(require_token)])
    def push_register(request: PushRegister) -> dict[str, object]:
        if pusher is None:
            raise HTTPException(status_code=404, detail="push is not available on this computer")
        pusher.devices.add(request.token, request.name, time.time())
        return {"registered": True, "ready": pusher.account is not None}

    @app.get("/api/push", dependencies=[Depends(require_token)])
    def push_state() -> dict[str, object]:
        if pusher is None:
            return {"available": False}
        return {"available": True, "ready": pusher.account is not None, "phones": len(pusher.devices.tokens())}

    @app.post("/api/push/test", dependencies=[Depends(require_token)])
    def push_test() -> dict[str, object]:
        if pusher is None:
            raise HTTPException(status_code=404, detail="push is not available on this computer")
        return {"sent": pusher.send_now()}

    # The vault shared by both computers (vault_sync.py): the last round, and one right now.
    @app.get("/api/vault/sync", dependencies=[Depends(require_token)])
    def vault_sync_state() -> dict[str, object]:
        if vault_syncer is None:
            return {"available": False}
        return {"available": True, "last": vault_syncer.last.to_json() if vault_syncer.last is not None else None}

    @app.post("/api/vault/sync", dependencies=[Depends(require_token)])
    def vault_sync_now() -> dict[str, object]:
        if vault_syncer is None:
            raise HTTPException(status_code=404, detail="vault sync is off on this computer")
        return {"available": True, "last": vault_syncer.sync().to_json()}

    # SYNC on either HUD: a round here, one on the other computer's Brain, and a last one here to take what it sent.
    @app.post("/api/vault/sync/all", dependencies=[Depends(require_token)])
    def vault_sync_all() -> dict[str, object]:
        if vault_syncer is None:
            raise HTTPException(status_code=404, detail="vault sync is off on this computer")
        here = vault_syncer.sync().to_json()
        if not peer_ui_url:
            return {"here": here, "peer_set_up": False, "peer": None, "after": None}
        peer = peer_vault_sync(peer_ui_url, token)
        after = vault_syncer.sync().to_json() if peer is not None else None
        return {"here": here, "peer_set_up": True, "peer": peer, "after": after}

    @app.post("/api/peer/update", dependencies=[Depends(require_token)])
    def ask_peer_update() -> dict[str, object]:
        """Ask the other computer to update now (the Brain there starts its update script). The answer says
        whether it started, or that the other computer cannot be reached."""
        if update_peer is None:
            raise HTTPException(status_code=404, detail="no other computer is set up")
        answer = update_peer()
        return answer if answer is not None else {"started": False, "reason": "the other computer does not answer"}

    @app.get("/api/peer/update", dependencies=[Depends(require_token)])
    def peer_update_state() -> dict[str, object]:
        """The other computer's last update outcome."""
        if update_peer_state is None:
            raise HTTPException(status_code=404, detail="no other computer is set up")
        answer = update_peer_state()
        return answer if answer is not None else {"state": "unknown", "detail": "the other computer does not answer"}

    @app.post("/api/ears", dependencies=[Depends(require_token)])
    def ears_command(command: EarsCommand) -> dict[str, object]:
        if ears is None:
            raise HTTPException(status_code=503, detail="hands-free voice is off here")
        if command.on is not None:
            ears.set_on(command.on)
        if command.muted is not None:
            ears.mute(command.muted)
        if command.follow:
            ears.follow()
        return {"available": True, "on": ears.on, "state": ears.state}

    @app.post("/api/uploads", dependencies=[Depends(require_token)])
    def upload(request: UploadRequest) -> dict[str, object]:
        """A file for the next request (the HUD sends it base64); answers the id to attach it with."""
        if uploads_dir is None:
            raise HTTPException(status_code=404, detail="uploads are off on this Brain")
        try:
            data = base64.b64decode(request.data.split(",", 1)[-1], validate=True)
            path = uploads.save(uploads_dir, request.name, data)
        except (ValueError, binascii.Error) as exc:
            raise HTTPException(status_code=400, detail=str(exc) or "not a valid file") from exc
        return {"id": path.name, "name": request.name, "bytes": len(data)}

    @app.get("/api/conversations", dependencies=[Depends(require_token)])
    def list_conversations() -> list[dict[str, object]]:
        return [conversation.summary() for conversation in task_queue.conversations.recent(limit=300)]

    @app.put("/api/conversations/{conversation_id}/category", dependencies=[Depends(require_token)])
    def set_category(conversation_id: str, request: CategoryRequest) -> dict[str, bool]:
        """The user files a chat by hand; it syncs, and the later choice wins on both computers."""
        if not task_queue.conversations.set_category(conversation_id, request.category):
            raise HTTPException(status_code=404, detail="no such conversation")
        return {"saved": True}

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
        found = task_queue.workspaces.get(conversation_id) if task_queue.workspaces is not None else None
        return {**conversation.to_json(), "workspace": found.describe() if found is not None else ""}

    @app.post("/api/workspace", dependencies=[Depends(require_token)])
    def workspace_command(request: WorkspaceCommand) -> dict[str, object]:
        """/folder, /trust, /untrust for a chat (a new one when none is given)."""
        if task_queue.workspaces is None or not workspace_mod.is_command(request.command):
            raise HTTPException(status_code=400, detail="working folders are off here, or that is not /folder, /trust, "
                                                        "/untrust or /beta")
        cid = request.conversation_id
        if cid is None:
            cid = task_queue.conversations.create("Folder: " + request.command.partition(" ")[2][-60:]).id
        elif task_queue.conversations.get(cid) is None:
            raise HTTPException(status_code=404, detail="no such conversation")
        reply = task_queue.workspaces.command(cid, request.command)
        return {"conversation_id": cid, "text": reply or ""}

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

    @app.post("/api/tasks/{task_id}/cancel", dependencies=[Depends(require_token)])
    def cancel_task(task_id: str) -> dict[str, object]:
        task = task_queue.cancel(task_id)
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

    @app.post("/api/questions/ask", dependencies=[Depends(require_approval_secret)])
    def ask_question(request: QuestionAsk) -> dict[str, str]:
        """Blocks until the user answers the question, leaves it to Jarvis, or it expires."""
        return {"text": store().question(request.question, request.options, request.context)}

    def autopilot_state() -> dict[str, object]:
        pilot = approval_store.autopilot if approval_store is not None else None
        if pilot is None:
            return {"available": False, "on": False, "recent": []}
        return {"available": True, "on": pilot.is_on(), "recent": pilot.recent(10)}

    @app.get("/api/autopilot", dependencies=[Depends(require_token)])
    def get_autopilot() -> dict[str, object]:
        return autopilot_state()

    @app.post("/api/autopilot", dependencies=[Depends(require_token)])
    def set_autopilot(request: AutopilotSetting) -> dict[str, object]:
        pilot = approval_store.autopilot if approval_store is not None else None
        if pilot is None:
            raise HTTPException(status_code=503, detail="autopilot needs changes on, on this Brain")
        pilot.set_on(request.on)
        return autopilot_state()

    @app.get("/api/approvals", dependencies=[Depends(require_token)])
    def list_approvals() -> list[dict[str, object]]:
        return [] if approval_store is None else [a.to_json() for a in approval_store.pending()]

    @app.post("/api/approvals/{approval_id}", dependencies=[Depends(require_token)])
    def answer_approval(approval_id: str, request: ApprovalAnswer) -> dict[str, object]:
        decided = store().decide(approval_id, request.approve, request.answer)
        if decided is None:
            raise HTTPException(status_code=404, detail="no such approval")
        return decided.to_json()

    @app.post("/api/secrets/place", dependencies=[Depends(require_approval_secret)])
    def place_secret(request: SecretPlace) -> dict[str, str]:
        if secret_inbox is None:
            return {"text": "Secret intake is off on this Brain."}
        return {"text": secret_inbox.place(request.slot, request.target, request.key)}

    # Routines (routines.py): Jarvis sets them through his tools (approval secret); the user sees and cancels them.
    @app.post("/api/routines/tool", dependencies=[Depends(require_approval_secret)])
    def routine_tool(request: RoutineCall) -> dict[str, str]:
        if routine_store is None:
            return {"text": "Routines are off on this Brain."}
        if request.action == "list":
            return {"text": routines_mod.listing(routine_store.active())}
        if request.action == "cancel":
            cancelled = routine_store.cancel(request.id.strip())
            return {"text": f"Cancelled: {cancelled.describe()}" if cancelled else f"No routine {request.id!r}."}
        checked = routines_mod.check(request.kind.strip().lower(), request.text, request.time.strip(),
                                     request.days, request.date.strip(), datetime.now().date())
        if isinstance(checked, str):
            return {"text": f"Not scheduled: {checked}."}
        added = routine_store.add(request.kind.strip().lower(), request.text, request.time.strip(), *checked)
        if isinstance(added, str):
            return {"text": f"Not scheduled: {added}."}
        return {"text": f"Scheduled {added.describe()}. It reaches the user on Telegram."}

    @app.get("/api/routines", dependencies=[Depends(require_token)])
    def list_routines() -> list[dict[str, object]]:
        return [] if routine_store is None else [r.to_json() for r in routine_store.active()]

    @app.delete("/api/routines/{routine_id}", dependencies=[Depends(require_token)])
    def cancel_routine(routine_id: str) -> dict[str, bool]:
        if routine_store is None or routine_store.cancel(routine_id) is None:
            raise HTTPException(status_code=404, detail="no such routine")
        return {"cancelled": True}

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
        if artifacts_dir is None:
            return []
        return [a.to_json() for a in artifact_store.list_artifacts(artifacts_dir, PAGES_DIR)]

    def find_artifact(name: str) -> tuple[artifact_store.Artifact, str]:
        found = None if artifacts_dir is None else artifact_store.read_artifact(artifacts_dir, name, PAGES_DIR)
        if found is None:
            raise HTTPException(status_code=404, detail="no such artifact")
        return found

    @app.get("/api/artifacts/{name}/file", dependencies=[Depends(require_token)])
    def download_artifact(name: str) -> FileResponse:
        """A made file (docx, xlsx, pptx, pdf) as a download."""
        path = None if artifacts_dir is None else artifact_store.file_path(artifacts_dir, name)
        if path is None:
            raise HTTPException(status_code=404, detail="no such file")
        return FileResponse(path, filename=name, headers={"Cache-Control": "no-store"})

    @app.post("/api/artifacts/{name}/open", dependencies=[Depends(require_token)])
    def open_file(name: str) -> dict[str, bool]:
        """Open a made file in its own program on this computer (the HUD offers it only on the Brain's computer)."""
        path = None if artifacts_dir is None else artifact_store.file_path(artifacts_dir, name)
        if path is None:
            raise HTTPException(status_code=404, detail="no such file")
        if not hasattr(os, "startfile"):
            raise HTTPException(status_code=501, detail="opening files works on Windows only")
        os.startfile(path)  # Word, Excel, PowerPoint or the PDF viewer; our own files, no macros
        return {"opened": True}

    @app.post("/api/files/make", dependencies=[Depends(require_approval_secret)])
    def make_file(request: MakeFile) -> dict[str, str]:
        """Jarvis's make_file tool: a Word, Excel, PowerPoint or PDF file from one of his artifacts."""
        if artifacts_dir is None:
            return {"text": "Files cannot be made here: this Brain keeps no artifacts."}
        try:
            out = documents_mod.make(artifacts_dir, request.source, request.format)
        except documents_mod.FileError as exc:
            return {"text": f"No file was made: {exc}."}
        except Exception as exc:  # noqa: BLE001 - a library choked on the content; Jarvis can simplify it
            return {"text": f"No file was made: the {request.format} writer failed ({type(exc).__name__}: {exc})."}
        return {"text": f"Made {out.name} ({max(1, out.stat().st_size // 1024)} KB). The user sees it with a download "
                        "button; name the file in your answer."}

    def browser_action(chosen: browser_mod.Browser, request: BrowserCall) -> str:
        """Click, type, choose or press: the user approves what the page shows first, then it is done."""
        browser_mod.check_action(request.action, request.ref, request.text)
        target = chosen.target(request.action, request.ref)
        summary, detail = browser_mod.summarize(request.action, target, request.text)
        approval = store().open_custom(f"mcp__jarvis__browser_{request.action}", summary, detail)
        state = store().wait(approval.id)
        if state == approvals.REJECTED:
            return ("The user rejected this browser step, so it was not done. Do not try it another way; say what "
                    "you could not do and ask how to continue.")
        if state != approvals.APPROVED:
            return "The user did not answer in time, so this browser step was not done. Say so in your answer."
        page = chosen.act(request.action, request.ref, request.text, target)
        return f"Done: {summary}.\n\n{page.render()}"

    @app.post("/api/browser/tool", dependencies=[Depends(require_approval_secret)])
    def browser_tool(request: BrowserCall) -> dict[str, str]:
        """Jarvis's browser tools: open a page, read the current one, or take a screenshot (into uploads, which
        his runs may Read)."""
        if browser is None:
            return {"text": "The browser is off on this computer (JARVIS_BROWSER=0)."}
        try:
            if request.action in browser_mod.ACTIONS:
                return {"text": browser_action(browser, request)}
            if request.action == "open":
                return {"text": browser.open(request.url).render()}
            if request.action == "read":
                return {"text": browser.read().render()}
            if uploads_dir is None:
                return {"text": "Screenshots cannot be kept here."}
            return {"text": f"Screenshot saved: {browser.screenshot(uploads_dir)}. Look at it with Read."}
        except browser_mod.BrowserError as exc:
            return {"text": str(exc)}

    @app.get("/api/artifacts/{name}", dependencies=[Depends(require_token)])
    def get_artifact(name: str) -> dict[str, object]:
        artifact, content = find_artifact(name)
        return {**artifact.to_json(), "content": artifact_store.with_data(content, vault_dir),
                "live": artifact_store.data_source(content) is not None}

    @app.put("/api/artifacts/{name}/data", dependencies=[Depends(require_token)])
    def save_artifact_data(name: str, request: ArtifactData) -> dict[str, bool]:
        """A live page's change (a tick), sent by the HUD: written to the page's own vault file only."""
        _, content = find_artifact(name)
        if vault_dir is None:
            raise HTTPException(status_code=409, detail="no vault on this Brain")
        try:
            artifact_store.save_data(content, vault_dir, request.data)
        except (ValueError, OSError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"saved": True}

    return app


def _task_queue(settings: Settings, approval_secret: str = "",
                pilot: autopilot_mod.Autopilot | None = None) -> tuple[tasks.TaskQueue, tasks.ClaudeCode]:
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
        artifact_store.migrate(settings.data_dir / "artifacts", artifacts_dir, settings.origin)  # once, never deletes
    agent = tasks.ClaudeCode(
        workdir=vault or projects,
        extra_dirs=(projects, chats, data / "uploads") if vault else (chats, data / "uploads"),
        instructions=tasks.system_prompt(vault, projects, backup=settings.backup, chats=chats, changes=changes),
        oauth_token=settings.claude_oauth_token,
        memory=memory,
        memory_writable=not settings.backup and not settings.beta,  # a beta reads the vault, never writes it
        team_file=team.write_team_file(data / "team.json", extra_tools=(
            *(tasks.WEB_TOOLS if settings.web else ()), *((gemini_mcp.TOOL,) if use_gemini else ()))),
        web=settings.web,
        approvals_config=approvals_config,
        mcp_config=mcp_file if use_gemini else None,
        mcp_tools=(gemini_mcp.TOOL,) if use_gemini else (),
        mcp_instructions=gemini_mod.TOOL_INSTRUCTIONS if use_gemini else "",
        gemini_route=use_gemini,
        local_strong=settings.local_tier == "strong",
        connectors=settings.connectors,
        browser=settings.browser and changes and not settings.backup,
        live=tuple(artifact_store.live_pages(PAGES_DIR)) if vault is not None and not settings.backup else (),
        # Jarvis's own MCP servers from the vault, in the version approved on this computer (not on the backup).
        mcps=mcps.McpRegistry(vault / mcps.MCPS_DIR, data) if vault is not None and not settings.backup else None,
        mcps_config=data / "mcp-run.json",
        skills_dir=skills_dir,
        skills_plugin=data / "skills-plugin" if skills_dir is not None else None,
        skills_imported=data / "imported-skills",
        artifacts_dir=artifacts_dir,
        autopilot=pilot.is_on if pilot is not None and changes else None,
    )
    local = OllamaChat(
        settings.local_model, memory,
        allowed=(lambda: True) if settings.local_on_battery else (lambda: not power_mod.on_battery()),
    ) if settings.local_model else None
    chats.mkdir(parents=True, exist_ok=True)
    queue = tasks.TaskQueue(agent, ConversationStore(data / "conversations.json", transcripts=chats,
                                                     origin=settings.origin),  # each computer reviews its own chats
                            log_path=data / "runs.jsonl", local=local, artifacts_dir=artifacts_dir,
                            gemini=gemini_mod.GeminiChat(gemini_cli, memory) if use_gemini else None,
                            hold=limits.ClaudeHold(),
                            workspaces=None if settings.backup else workspace_mod.Workspaces(
                                data / "workspaces.json",
                                beta_dir=None if settings.beta else ROOT.parent / f"{ROOT.name}-beta"))
    return queue, agent


def artifact_folder(settings: Settings) -> Path | None:
    """Artifacts live in the vault, so both computers share them through the vault sync; the backup writes nothing."""
    return None if settings.backup else artifact_store.shared_folder(settings.vault_dir, settings.data_dir / "artifacts")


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


def _alert_sender(settings: Settings) -> watchdog.Send:
    """Alerts go to Jarvis's own bot, else job-finder's; with neither they only reach the log."""
    if settings.jarvis_telegram_token and settings.jarvis_telegram_chat_id:
        from jarvis.brain.telegram_channel import BotApi

        api, chat = BotApi(settings.jarvis_telegram_token), settings.jarvis_telegram_chat_id

        def to_jarvis_bot(text: str) -> None:
            api.send(chat, text)

        return to_jarvis_bot
    if settings.telegram_token and settings.telegram_chat_id:
        from jobfinder.http import UrllibPoster
        from jobfinder.telegram import TelegramBot

        bot = TelegramBot(settings.telegram_token, UrllibPoster(timeout_s=30.0))
        job_chat = settings.telegram_chat_id

        def to_jobfinder_bot(text: str) -> None:
            bot.send_message(job_chat, text)

        return to_jobfinder_bot

    def log_only(text: str) -> None:
        print(f"alert (no Telegram set up): {text}", file=sys.stderr)

    return log_only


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
        try:  # quiet chats get a category first, so the memory review files what it keeps under it
            queue.categorize_idle()
        except Exception as exc:  # the thread must outlive one bad call
            print(f"categorizing chats failed: {exc}", file=sys.stderr)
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
    # Autopilot (autopilot.py): ordinary changes without an approval each, only where changes are on.
    pilot = (autopilot_mod.Autopilot(settings.data_dir)
             if approval_secret and not settings.backup and not settings.beta else None)
    queue, agent = _task_queue(settings, approval_secret, pilot)
    uploads_dir = settings.data_dir / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    uploads.clean(uploads_dir)
    if not settings.backup and not settings.beta and settings.vault_dir is not None:
        threading.Thread(target=_review_forever, args=(queue,), daemon=True).start()
    daily = _daily_brief(settings, queue, agent)
    # Sync with the other computer: its own listener on the Tailscale address, its own token (sync.py).
    sync_client = None
    markers = daily_mod.DailyMarkers(settings.data_dir / "daily.json", settings.origin)
    routine_store = None if settings.backup or settings.beta else routines_mod.RoutineStore(settings.data_dir / "routines.json",
                                                                          settings.origin)
    if settings.sync:
        jobs = sync.JobFinderData.at(settings.jobfinder_dir) if (settings.jobfinder_dir / "pyproject.toml").exists() \
            else None
        update_file = settings.data_dir / sync.UPDATE_STATUS
        sync_app = sync.build_sync_app(queue.conversations, settings.sync_token, settings.origin, jobs, markers,
                                       queue.run_log, routine_store,
                                       start_update=sync.start_update_task,
                                       update_status=lambda: sync.read_update_status(update_file))
        threading.Thread(target=_serve_forever, args=(sync_app, settings.sync_host, settings.sync_port),
                         daemon=True).start()
        sync_client = sync.SyncClient(settings.peer_url, settings.sync_token, settings.origin, queue.conversations,
                                      settings.data_dir / "sync-state.json", jobs=jobs, markers=markers,
                                      runs=queue.run_log, routines=routine_store)
        threading.Thread(target=sync.sync_forever, args=(sync_client,), daemon=True).start()
    tasks_today = daily_mod.DailyCoordinator(markers, sync_client)
    # Tokens pasted into a request never reach the chat: cut out and filed by place_secret (secret_intake.py).
    secret_box = None
    if approval_secret and not settings.backup and not settings.beta:
        secret_box = SecretInbox(settings.data_dir, {"jarvis-env": ROOT / ".env", "jobfinder-env": settings.jobfinder_dir / ".env"})
        queue.secrets = secret_box
    approval_store = approvals.ApprovalStore(autopilot=pilot) if approval_secret else None
    # The computer stays awake (the screen may turn off) while a request runs or waits for the user (power.py).
    keeper = None
    if settings.keep_awake and not settings.backup and not settings.beta:
        keeper = power_mod.AwakeWhileBusy(
            busy=lambda: bool(queue.running()) or (approval_store is not None and bool(approval_store.pending())),
            awake=power_mod.default_awake())
        threading.Thread(target=keeper.forever, daemon=True).start()
    # The phone is pinged the moment a request starts or stops waiting (push.py); quiet until Firebase is set up.
    pusher = None
    if approval_store is not None and not settings.backup and not settings.beta:
        pusher = push_mod.build(settings.data_dir)
        approval_store.subscribe(pusher.notify)

    def listen() -> bool:
        """This computer reads Telegram: the desktop always, the laptop while the desktop is unreachable."""
        if settings.origin == "desktop" or sync_client is None:
            return True
        return sync_client.last is not None and not sync_client.last.reachable

    # The watchdog (R2): alerts on Telegram, a check every 5 minutes, and the usage limit and login events.
    to_telegram = (lambda text: None) if settings.beta else _alert_sender(settings)  # a beta tells nobody
    alerts = watchdog.Alerts(to_telegram, settings.data_dir / "watchdog.json")
    queue.notify = alerts.event
    # The vault, shared with the other computer through its git remote: synced on a timer (vault_sync.py).
    vault_syncer = None
    if (settings.vault_sync and settings.vault_dir is not None and (settings.vault_dir / ".git").exists()
            and not settings.backup and not settings.beta):
        vault_syncer = vault_sync_mod.VaultSync(settings.vault_dir, settings.origin, notify=alerts.event)
        threading.Thread(target=vault_syncer.forever, daemon=True).start()

    def background_done(task: tasks.Task) -> None:
        """A /bg request finished: its answer to Telegram, in pieces under the limit."""
        from jarvis.brain.telegram_channel import chunks

        head = "✅ Done in the background" if task.state == "done" else "⚠️ The background job failed"
        for piece in chunks(f"{head}: {task.prompt[:80]}\n\n{task.answer}"):
            to_telegram(piece)

    queue.on_finished = background_done
    # Routines (stage P): each due occurrence claimed across both computers, then sent or run.
    if routine_store is not None:
        scheduler = routines_mod.Scheduler(routine_store, tasks_today, to_telegram,
                                           lambda text: routines_mod.run_and_wait(queue, text))
        threading.Thread(target=scheduler.forever, daemon=True).start()
    jobfinder_here = (settings.jobfinder_dir / ".env").is_file() and not settings.backup
    dog = watchdog.Watchdog(
        alerts, last_sync=lambda: sync_client.last if sync_client is not None else None,
        daily_ok_today=(lambda: any(m.ok is True for m in markers.today("jobfinder", daily_mod.local_day())))
        if jobfinder_here else None,
        speaks=listen)
    if not settings.beta:
        threading.Thread(target=dog.forever, daemon=True).start()
    if settings.autoupdate and not settings.backup:
        threading.Thread(target=updater.Updater(ROOT, queue.request_lock, alerts).forever, daemon=True).start()
    # Speech to text with Gemini, for Telegram's voice messages and the app's microphone (WebView2 has no
    # speech recognition of its own).
    from jarvis.brain import gemini as gemini_mod

    voice_dir = settings.data_dir / "voice"
    gemini_hear = (gemini_mod.transcriber(settings.data_dir / "gemini-settings.json", voice_dir)
                   if settings.gemini and gemini_mod.find_agy() else None)
    # Local Whisper first (local_speech.py, the audio stays here); Gemini only if the local model fails.
    if settings.stt_local and not settings.beta:
        from jarvis.brain import local_speech

        hear: Callable[[Path], str | None] | None = local_speech.local_transcriber(settings.stt_model, gemini_hear)
    else:
        hear = gemini_hear
    # Hands-free voice: the microphone opens only while a window polls and the ears are on (ears.py).
    ears = ears_mod.Ears(settings.data_dir, hear) if settings.ears else None
    if ears is not None:
        threading.Thread(target=ears.run_forever, daemon=True).start()
    # Jarvis's browser (browser.py): Edge opens on the first tool call, only where changes are on.
    browser = (browser_mod.Browser(settings.data_dir, headless=settings.browser_headless)
               if settings.browser and approval_secret and not settings.backup else None)
    if browser is not None:
        threading.Thread(target=browser.close_idle_forever, daemon=True).start()
    # Telegram (stage T): the desktop reads Jarvis's bot; the laptop only while the desktop is unreachable.
    if settings.jarvis_telegram_token and settings.jarvis_telegram_chat_id:
        from jarvis.brain.telegram_channel import BotApi, TelegramChannel

        channel = TelegramChannel(BotApi(settings.jarvis_telegram_token), settings.jarvis_telegram_chat_id, queue,
                                  settings.data_dir / "telegram.json", approval_store, listen,
                                  transcriber=hear, voice_dir=voice_dir, mcps=agent.mcps,
                                  routines=routine_store, uploads_dir=uploads_dir, workspaces=queue.workspaces,
                                  artifacts_dir=artifact_folder(settings))
        threading.Thread(target=channel.run_forever, daemon=True).start()
    app = create_app(
        settings.token,
        live_status(settings, queue, daily, sync_client, vault_syncer, keeper, pusher,
                    usage=UsageMemory(settings.data_dir / "claude-usage.json", lambda: agent.rate_limit),
                    gemini_quota=(gemini_mod.UsageReader(gemini_mod.find_agy()).get if gemini_hear is not None else None)),
        (lambda: []) if settings.backup else lambda: inbox.job_matches(settings.jobfinder_dir),
        (lambda key, name: False) if settings.backup else lambda key, name: inbox.answer(settings.jobfinder_dir, key, name),
        queue,
        role=settings.role,
        primary_url=settings.primary_url,
        cors_origins=settings.cors_origins,
        sync_on=settings.sync,
        computer=settings.origin,
        peer_ui_url=peer_ui_url(settings.peer_url, settings.port) if settings.sync else "",
        update_peer=(lambda: sync_client.request_update()) if sync_client is not None else None,
        update_peer_state=(lambda: sync_client.peer_update_state()) if sync_client is not None else None,
        app_dir=settings.data_dir / "app",
        vault_syncer=vault_syncer,
        pusher=pusher,
        daily=daily,
        approval_store=approval_store,
        approval_secret=approval_secret,
        artifacts_dir=artifact_folder(settings),
        daily_tasks=tasks_today,
        mcp_registry=agent.mcps,
        routine_store=routine_store,
        secret_inbox=secret_box,
        uploads_dir=uploads_dir,
        vault_dir=settings.vault_dir,
        transcriber=hear,
        voice_dir=voice_dir,
        speaker=tts_mod.edge_speaker(settings.voice_en, settings.voice_he) if settings.tts else None,
        ears=ears,
        browser=browser,
        beta=settings.beta,
    )
    if daily is not None and daily.configured:
        threading.Thread(target=_brief_forever, args=(daily, brief.parse_time(settings.brief_time),
                                                       app.state.brief_lock, tasks_today), daemon=True).start()
    for extra in settings.extra_hosts:
        threading.Thread(target=_serve_forever, args=(app, extra, settings.port), daemon=True).start()
    hosts = ", ".join(f"http://{h}:{settings.port}/" for h in (settings.host, *settings.extra_hosts))
    print(f"Jarvis Brain ({settings.role}, origin {settings.origin}) on {hosts}"
          + (f"; sync on {settings.sync_host}:{settings.sync_port} with {settings.peer_url}" if settings.sync else ""))
    try:
        uvicorn.run(app, host=settings.host, port=settings.port, log_level="warning")
    finally:
        if browser is not None:
            browser.close()  # Edge does not outlive the Brain
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
