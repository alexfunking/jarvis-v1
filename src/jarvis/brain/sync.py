"""Sync between the desktop and the laptop over Tailscale (N7, docs/sync.md), for Jarvis's conversations.

Each computer runs a second listener, on its Tailscale address only (`JARVIS_SYNC_HOST`, port 8710), that
serves nothing but `/sync/v1/...`, each route behind `JARVIS_SYNC_TOKEN` (the same value on both computers,
never the HUD's token). Every five minutes, and at start, the client asks the peer (`JARVIS_PEER_URL`) what
changed since the last pull, merges it (conversations.merge), then pushes what changed here since the last
push. Cursors are each side's own clock, so clock differences between the computers do not matter. A peer
that is off is silent; other errors are logged at most once an hour, with no chat text.
"""

from __future__ import annotations

import json
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated, Final

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from jarvis.brain.conversations import ConversationStore
from jarvis.brain.daily import DailyMarkers
from jarvis.brain.routines import RoutineStore
from jarvis.brain.runlog import RunLog

VERSION: Final = 1
PROBE_SECONDS: Final = 2.0
REQUEST_SECONDS: Final = 30.0
EVERY_SECONDS: Final = 5 * 60
PUSH_BATCH: Final = 100
JOBS_PAGE: Final = 500  # job-finder records per request (jobs carry their descriptions)
JOBS_PAGES_PER_SYNC: Final = 200  # a cap per collection and direction, so one sync never runs forever
# What this client asks for and sends per request: about 1 MB of jobs. A 5 MB page over a relayed Tailscale link was
# cut off now and then (WinError 10054, 6.12.2026); a smaller page fails less and loses less when it does.
CLIENT_JOBS_PAGE: Final = 100
RETRIES: Final = 1  # a request cut off in transit is tried once more
RUNS_PAGE: Final = 1000  # run log lines per request
ERROR_LOG_SECONDS: Final = 60 * 60
UPDATE_TASK: Final = "Jarvis Update"  # the on-demand task of scripts/register_update_task.ps1
UPDATE_STATUS: Final = "update-status.json"  # written by scripts/update_jarvis.ps1 in data/


@dataclass(frozen=True, slots=True)
class SyncResult:
    at: float
    reachable: bool
    ok: bool
    pulled: int = 0
    pushed: int = 0
    reason: str = ""
    jobs_in: int = 0  # job-finder records merged here
    jobs_out: int = 0  # job-finder records sent to the peer


@dataclass(slots=True)
class SyncState:
    """The cursors: `pull` on the peer's clock, `push` on this computer's clock; job-finder's per collection."""

    pull: float = 0.0
    push: float = 0.0
    jobs_pull: dict[str, str] = field(default_factory=dict)
    jobs_push: dict[str, str] = field(default_factory=dict)
    daily_pull: float = 0.0
    daily_push: float = 0.0
    runs_pull: int = 0  # how many of the peer's own run log lines were pulled
    runs_push: int = 0  # how many of this computer's own lines were sent
    routines_pull: float = 0.0
    routines_push: float = 0.0

    @classmethod
    def load(cls, path: Path) -> SyncState:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(float(data.get("pull", 0.0)), float(data.get("push", 0.0)),
                       {str(k): str(v) for k, v in dict(data.get("jobs_pull", {})).items()},
                       {str(k): str(v) for k, v in dict(data.get("jobs_push", {})).items()},
                       float(data.get("daily_pull", 0.0)), float(data.get("daily_push", 0.0)),
                       int(data.get("runs_pull", 0)), int(data.get("runs_push", 0)),
                       float(data.get("routines_pull", 0.0)), float(data.get("routines_push", 0.0)))
        except (OSError, ValueError, AttributeError, TypeError):
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self)), encoding="utf-8")


class PushBody(BaseModel):
    origin: str = Field(max_length=20)
    conversations: list[dict[str, object]] = Field(max_length=PUSH_BATCH)


class RunsBody(BaseModel):
    origin: str = Field(max_length=20)
    entries: list[dict[str, object]] = Field(max_length=RUNS_PAGE)


class MarkersBody(BaseModel):
    origin: str = Field(max_length=20)
    markers: list[dict[str, object]] = Field(max_length=1000)


class RoutinesBody(BaseModel):
    origin: str = Field(max_length=20)
    routines: list[dict[str, object]] = Field(max_length=1000)


class ClaimBody(BaseModel):
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    task: str = Field(max_length=40)
    origin: str = Field(max_length=20)


class JobsBody(BaseModel):
    origin: str = Field(max_length=20)
    records: list[dict[str, object]] = Field(max_length=JOBS_PAGE)


@dataclass(frozen=True, slots=True)
class JobFinderData:
    """job-finder's data on this computer: its database and labels file. The merge rules are job-finder's own
    (jobfinder.sync); this module only moves the records."""

    db: Path
    labels: Path

    @classmethod
    def at(cls, jobfinder_dir: Path) -> JobFinderData:
        return cls(jobfinder_dir / "data" / "jobs.db", jobfinder_dir / "data" / "labels.jsonl")

    def collections(self) -> tuple[str, ...]:
        from jobfinder.sync import COLLECTIONS
        return tuple(COLLECTIONS)

    def export(self, collection: str, cursor: str, limit: int) -> tuple[list[dict[str, object]], str]:
        from jobfinder.storage import JobStore
        from jobfinder.sync import export_changes

        store = JobStore.open(self.db)
        try:
            return export_changes(store, self.labels, collection, cursor, limit)
        finally:
            store.close()

    def merge(self, collection: str, records: list[dict[str, object]]) -> int:
        from jobfinder.storage import JobStore
        from jobfinder.sync import import_changes

        store = JobStore.open(self.db)
        try:
            return import_changes(store, self.labels, collection, records)
        finally:
            store.close()


def start_update_task() -> bool:
    """Start the on-demand 'Jarvis Update' task (outside this Brain, which the update restarts). False when the
    task is not registered here or Windows refuses; a run already going is kept, not doubled."""
    try:
        done = subprocess.run(["schtasks", "/Run", "/TN", UPDATE_TASK], capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def read_update_status(path: Path) -> dict[str, object]:
    """The last update's outcome (state, detail, from, to, at): no output, nothing secret."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))  # PowerShell 5 writes a byte-order mark
    except (OSError, ValueError):
        return {"state": "none", "detail": "no update has run here yet"}
    return data if isinstance(data, dict) else {"state": "none", "detail": "no update has run here yet"}


def build_sync_app(store: ConversationStore, token: str, origin: str, jobs: JobFinderData | None = None,
                   markers: DailyMarkers | None = None, runs: RunLog | None = None,
                   routines: RoutineStore | None = None,
                   start_update: Callable[[], bool] | None = None,
                   update_status: Callable[[], dict[str, object]] | None = None) -> FastAPI:
    """The sync listener's app: only /sync/v1, every route behind the sync token."""
    app = FastAPI(title="Jarvis sync", docs_url=None, redoc_url=None, openapi_url=None)

    def require_sync_token(authorization: Annotated[str | None, Header()] = None) -> None:
        scheme, _, given = (authorization or "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(given.encode(), token.encode()):
            raise HTTPException(status_code=401, detail="missing or wrong sync token")

    @app.get("/sync/v1/hello", dependencies=[Depends(require_sync_token)])
    def hello() -> dict[str, object]:
        return {"origin": origin, "version": VERSION}

    @app.get("/sync/v1/changes", dependencies=[Depends(require_sync_token)])
    def changes(since: float = 0.0) -> dict[str, object]:
        records, cursor = store.changes_since(since)
        return {"origin": origin, "cursor": cursor, "conversations": records}

    @app.post("/sync/v1/changes", dependencies=[Depends(require_sync_token)])
    def receive(body: PushBody) -> dict[str, int]:
        if body.origin == origin:
            raise HTTPException(status_code=409, detail="a computer does not sync with itself")
        return {"merged": store.apply_remote(body.conversations)}

    def run_log() -> RunLog:
        if runs is None:
            raise HTTPException(status_code=404, detail="no run log here")
        return runs

    @app.get("/sync/v1/runs", dependencies=[Depends(require_sync_token)])
    def run_changes(since: int = 0) -> dict[str, object]:
        entries, cursor = run_log().own_since(max(0, since), RUNS_PAGE)
        return {"origin": origin, "cursor": cursor, "entries": entries}

    @app.post("/sync/v1/runs", dependencies=[Depends(require_sync_token)])
    def receive_runs(body: RunsBody) -> dict[str, int]:
        if body.origin == origin:
            raise HTTPException(status_code=409, detail="a computer does not sync with itself")
        return {"merged": run_log().merge(body.entries)}

    def daily() -> DailyMarkers:
        if markers is None:
            raise HTTPException(status_code=404, detail="no daily markers here")
        return markers

    @app.get("/sync/v1/daily", dependencies=[Depends(require_sync_token)])
    def daily_changes(since: float = 0.0) -> dict[str, object]:
        records, cursor = daily().changes_since(since)
        return {"origin": origin, "cursor": cursor, "markers": records}

    @app.post("/sync/v1/daily", dependencies=[Depends(require_sync_token)])
    def receive_daily(body: MarkersBody) -> dict[str, int]:
        if body.origin == origin:
            raise HTTPException(status_code=409, detail="a computer does not sync with itself")
        return {"merged": daily().apply_remote(body.markers)}

    @app.get("/sync/v1/update", dependencies=[Depends(require_sync_token)])
    def update_state() -> dict[str, object]:
        """The last update here: what the other computer asks before it starts one."""
        return update_status() if update_status is not None else {"state": "none", "detail": "updates are off here"}

    @app.post("/sync/v1/update", dependencies=[Depends(require_sync_token)])
    def request_update() -> dict[str, object]:
        """The other computer asks this one to update now. Only the fixed task starts; no input is taken."""
        if start_update is None:
            raise HTTPException(status_code=404, detail="updates are off here")
        started = start_update()
        return {"started": started, "origin": origin}

    @app.post("/sync/v1/claim", dependencies=[Depends(require_sync_token)])
    def claim(body: ClaimBody) -> dict[str, object]:
        """The other computer wants to run a daily task: refused when this one ran it ok today or is running it."""
        if body.origin == origin:
            raise HTTPException(status_code=409, detail="a computer does not claim from itself")
        held = daily().blocker(body.day, body.task, body.origin)
        if held is not None:
            return {"granted": False, "holder": held.origin, "done": held.ok is True}
        daily().claim(body.day, body.task, origin=body.origin)
        return {"granted": True, "holder": body.origin, "done": False}

    def routine_store() -> RoutineStore:
        if routines is None:
            raise HTTPException(status_code=404, detail="no routines here")
        return routines

    @app.get("/sync/v1/routines", dependencies=[Depends(require_sync_token)])
    def routine_changes(since: float = 0.0) -> dict[str, object]:
        records, cursor = routine_store().changes_since(since)
        return {"origin": origin, "cursor": cursor, "routines": records}

    @app.post("/sync/v1/routines", dependencies=[Depends(require_sync_token)])
    def receive_routines(body: RoutinesBody) -> dict[str, int]:
        if body.origin == origin:
            raise HTTPException(status_code=409, detail="a computer does not sync with itself")
        return {"merged": routine_store().apply_remote(body.routines)}

    def job_collection(collection: str) -> JobFinderData:
        if jobs is None or collection not in jobs.collections():
            raise HTTPException(status_code=404, detail="no such collection")
        return jobs

    @app.get("/sync/v1/jobs/{collection}", dependencies=[Depends(require_sync_token)])
    def job_changes(collection: str, cursor: str = "", limit: int = JOBS_PAGE) -> dict[str, object]:
        records, after = job_collection(collection).export(collection, cursor, max(1, min(limit, JOBS_PAGE)))
        return {"origin": origin, "cursor": after, "records": records}

    @app.post("/sync/v1/jobs/{collection}", dependencies=[Depends(require_sync_token)])
    def receive_jobs(collection: str, body: JobsBody) -> dict[str, int]:
        if body.origin == origin:
            raise HTTPException(status_code=409, detail="a computer does not sync with itself")
        return {"merged": job_collection(collection).merge(collection, body.records)}

    return app


class SyncClient:
    """Pulls from the peer, then pushes to it. `http` is injected in tests."""

    def __init__(self, peer_url: str, token: str, origin: str, store: ConversationStore, state_path: Path,
                 http: httpx.Client | None = None, clock: Callable[[], float] = time.time,
                 jobs: JobFinderData | None = None, markers: DailyMarkers | None = None,
                 runs: RunLog | None = None, routines: RoutineStore | None = None) -> None:
        self._routines = routines
        self._jobs = jobs
        self._markers = markers
        self._runs = runs
        self._peer = peer_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {token}"}
        self._origin = origin
        self._store = store
        self._state_path = state_path
        self._http = http or httpx.Client()
        self._clock = clock
        self.last: SyncResult | None = None

    def sync_once(self) -> SyncResult:
        now = self._clock()
        try:
            hello = self._http.get(f"{self._peer}/sync/v1/hello", headers=self._headers, timeout=PROBE_SECONDS)
        except httpx.HTTPError:
            self.last = SyncResult(now, reachable=False, ok=False, reason="peer off")
            return self.last
        try:
            peer = self._json(hello)
            if peer.get("origin") == self._origin:
                raise ValueError("the peer has the same JARVIS_ORIGIN as this computer")
            state = SyncState.load(self._state_path)
            pulled = self._json(self._http.get(f"{self._peer}/sync/v1/changes", params={"since": state.pull},
                                               headers=self._headers, timeout=REQUEST_SECONDS))
            records = pulled.get("conversations")
            merged = self._store.apply_remote(records if isinstance(records, list) else [])
            cursor = pulled.get("cursor")
            state.pull = float(cursor) if isinstance(cursor, (int, float)) else state.pull
            mine, push_cursor = self._store.changes_since(state.push)
            for start in range(0, len(mine), PUSH_BATCH):
                self._json(self._http.post(f"{self._peer}/sync/v1/changes", headers=self._headers,
                                           timeout=REQUEST_SECONDS, json={
                                               "origin": self._origin, "conversations": mine[start:start + PUSH_BATCH]}))
            state.push = push_cursor
            state.save(self._state_path)
            if self._markers is not None:
                self._sync_markers(state)
            if self._runs is not None:
                self._sync_runs(state)
            if self._routines is not None:
                self._sync_routines(state)
            jobs_in, jobs_out = self._sync_jobs(state) if self._jobs is not None else (0, 0)
        except (httpx.HTTPError, ValueError, TypeError, OSError) as exc:
            self.last = SyncResult(now, reachable=True, ok=False, reason=_reason(exc))
            return self.last
        self.last = SyncResult(now, reachable=True, ok=True, pulled=merged, pushed=len(mine),
                               jobs_in=jobs_in, jobs_out=jobs_out)
        return self.last

    def _sync_markers(self, state: SyncState) -> None:
        assert self._markers is not None
        response = self._http.get(f"{self._peer}/sync/v1/daily", params={"since": state.daily_pull},
                                  headers=self._headers, timeout=REQUEST_SECONDS)
        if response.status_code == 404:
            return  # the peer has no daily markers yet
        page = self._json(response)
        records = page.get("markers")
        self._markers.apply_remote(records if isinstance(records, list) else [])
        cursor = page.get("cursor")
        state.daily_pull = float(cursor) if isinstance(cursor, (int, float)) else state.daily_pull
        mine, after = self._markers.changes_since(state.daily_push)
        if mine:
            self._json(self._http.post(f"{self._peer}/sync/v1/daily", headers=self._headers, timeout=REQUEST_SECONDS,
                                       json={"origin": self._origin, "markers": mine}))
        state.daily_push = after
        state.save(self._state_path)

    def _sync_routines(self, state: SyncState) -> None:
        assert self._routines is not None
        response = self._http.get(f"{self._peer}/sync/v1/routines", params={"since": state.routines_pull},
                                  headers=self._headers, timeout=REQUEST_SECONDS)
        if response.status_code == 404:
            return  # the peer has no routines yet
        page = self._json(response)
        records = page.get("routines")
        self._routines.apply_remote(records if isinstance(records, list) else [])
        cursor = page.get("cursor")
        state.routines_pull = float(cursor) if isinstance(cursor, (int, float)) else state.routines_pull
        mine, after = self._routines.changes_since(state.routines_push)
        if mine:
            self._json(self._http.post(f"{self._peer}/sync/v1/routines", headers=self._headers,
                                       timeout=REQUEST_SECONDS, json={"origin": self._origin, "routines": mine}))
        state.routines_push = after
        state.save(self._state_path)

    def _sync_runs(self, state: SyncState) -> None:
        """The peer's own run log lines in, this computer's own out; neither side ever sends back."""
        assert self._runs is not None
        url = f"{self._peer}/sync/v1/runs"
        for _ in range(JOBS_PAGES_PER_SYNC):
            response = self._http.get(url, params={"since": state.runs_pull}, headers=self._headers,
                                      timeout=REQUEST_SECONDS)
            if response.status_code == 404:
                return  # the peer has no run log sync yet
            page = self._json(response)
            entries = page.get("entries")
            if not isinstance(entries, list) or not entries:
                break
            self._runs.merge(entries)
            cursor = page.get("cursor")
            state.runs_pull = int(cursor) if isinstance(cursor, int) else state.runs_pull + len(entries)
            state.save(self._state_path)
        for _ in range(JOBS_PAGES_PER_SYNC):
            mine, after = self._runs.own_since(state.runs_push, RUNS_PAGE)
            if not mine:
                break
            self._json(self._http.post(url, headers=self._headers, timeout=REQUEST_SECONDS,
                                       json={"origin": self._origin, "entries": mine}))
            state.runs_push = after
            state.save(self._state_path)

    def request_update(self) -> dict[str, object] | None:
        """Ask the peer to update now (its scripts/update_jarvis.ps1 runs outside its Brain). The peer's answer,
        or None when it cannot be reached."""
        try:
            response = self._http.post(f"{self._peer}/sync/v1/update", headers=self._headers, timeout=REQUEST_SECONDS)
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return {"started": False, "reason": f"the peer answered {response.status_code}"}
        data = response.json()
        return data if isinstance(data, dict) else None

    def peer_update_state(self) -> dict[str, object] | None:
        """The peer's last update outcome, or None when it cannot be reached."""
        try:
            response = self._http.get(f"{self._peer}/sync/v1/update", headers=self._headers, timeout=PROBE_SECONDS * 3)
        except httpx.HTTPError:
            return None
        data = response.json() if response.status_code == 200 else None
        return data if isinstance(data, dict) else None

    def request_claim(self, day: str, task: str) -> bool | None:
        """Ask the peer to let this computer run `task` today: True granted, False refused, None unreachable."""
        try:
            response = self._http.post(f"{self._peer}/sync/v1/claim", headers=self._headers, timeout=PROBE_SECONDS * 3,
                                       json={"day": day, "task": task, "origin": self._origin})
        except httpx.HTTPError:
            return None
        if response.status_code == 404:
            return None  # an older peer without claims: like one that is off
        data = self._json(response)
        return bool(data.get("granted"))

    def _sync_jobs(self, state: SyncState) -> tuple[int, int]:
        """job-finder's collections, pulled then pushed page by page; the state is saved after every page, so a
        long first sync that is cut off goes on from there next time."""
        assert self._jobs is not None
        merged = sent = 0
        for collection in self._jobs.collections():
            url = f"{self._peer}/sync/v1/jobs/{collection}"
            for _ in range(JOBS_PAGES_PER_SYNC):
                cursor = state.jobs_pull.get(collection, "")
                response = self._retrying(lambda: self._http.get(
                    url, params={"cursor": cursor, "limit": CLIENT_JOBS_PAGE}, headers=self._headers,
                    timeout=REQUEST_SECONDS))
                if response.status_code == 404:
                    return merged, sent  # the peer has no job-finder sync yet
                page = self._json(response)
                records = page.get("records")
                if not isinstance(records, list) or not records:
                    break
                merged += self._jobs.merge(collection, records)
                state.jobs_pull[collection] = str(page.get("cursor", ""))
                state.save(self._state_path)
            for _ in range(JOBS_PAGES_PER_SYNC):
                records, after = self._jobs.export(collection, state.jobs_push.get(collection, ""), CLIENT_JOBS_PAGE)
                if not records:
                    break
                body = {"origin": self._origin, "records": records}
                self._json(self._retrying(lambda: self._http.post(url, headers=self._headers, timeout=REQUEST_SECONDS,
                                                                  json=body)))
                sent += len(records)
                state.jobs_push[collection] = after
                state.save(self._state_path)
        return merged, sent

    @staticmethod
    def _retrying(send: Callable[[], httpx.Response]) -> httpx.Response:
        """One request, tried again when the connection was cut in transit (the merge on the peer is idempotent)."""
        for attempt in range(RETRIES + 1):
            try:
                return send()
            except httpx.TransportError:
                if attempt == RETRIES:
                    raise
        raise AssertionError("unreachable")

    @staticmethod
    def _json(response: httpx.Response) -> Mapping[str, object]:
        if response.status_code != 200:
            raise ValueError(f"peer answered {response.status_code}")
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError("peer sent no object")
        return data


def _reason(exc: Exception) -> str:
    """A short reason for the log: never the data."""
    return f"{type(exc).__name__}: {str(exc)[:120]}"


def sync_forever(client: SyncClient, every: float = EVERY_SECONDS) -> None:
    """At start and every `every` seconds. A peer that is off is silent; an error is logged once an hour."""
    last_logged = 0.0
    while True:
        try:
            result = client.sync_once()
            if result.reachable and not result.ok and time.time() - last_logged > ERROR_LOG_SECONDS:
                print(f"sync with the peer failed: {result.reason}", file=sys.stderr)
                last_logged = time.time()
        except Exception as exc:  # the thread must outlive one bad sync
            if time.time() - last_logged > ERROR_LOG_SECONDS:
                print(f"sync crashed: {_reason(exc)}", file=sys.stderr)
                last_logged = time.time()
        time.sleep(every)
