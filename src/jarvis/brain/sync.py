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
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Final

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from jarvis.brain.conversations import ConversationStore

VERSION: Final = 1
PROBE_SECONDS: Final = 2.0
REQUEST_SECONDS: Final = 30.0
EVERY_SECONDS: Final = 5 * 60
PUSH_BATCH: Final = 100
ERROR_LOG_SECONDS: Final = 60 * 60


@dataclass(frozen=True, slots=True)
class SyncResult:
    at: float
    reachable: bool
    ok: bool
    pulled: int = 0
    pushed: int = 0
    reason: str = ""


@dataclass(slots=True)
class SyncState:
    """The cursors: `pull` on the peer's clock, `push` on this computer's clock."""

    pull: float = 0.0
    push: float = 0.0

    @classmethod
    def load(cls, path: Path) -> SyncState:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(float(data.get("pull", 0.0)), float(data.get("push", 0.0)))
        except (OSError, ValueError, AttributeError):
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self)), encoding="utf-8")


class PushBody(BaseModel):
    origin: str = Field(max_length=20)
    conversations: list[dict[str, object]] = Field(max_length=PUSH_BATCH)


def build_sync_app(store: ConversationStore, token: str, origin: str) -> FastAPI:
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

    return app


class SyncClient:
    """Pulls from the peer, then pushes to it. `http` is injected in tests."""

    def __init__(self, peer_url: str, token: str, origin: str, store: ConversationStore, state_path: Path,
                 http: httpx.Client | None = None, clock: Callable[[], float] = time.time) -> None:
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
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            self.last = SyncResult(now, reachable=True, ok=False, reason=_reason(exc))
            return self.last
        self.last = SyncResult(now, reachable=True, ok=True, pulled=merged, pushed=len(mine))
        return self.last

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
