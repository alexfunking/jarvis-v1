"""`jarvis-daily`: what job-finder's daily.cmd asks before and after its run (daily.py).

    jarvis-daily claim jobfinder        exit 0: run it; exit 3: skip, the other computer ran it or is running it
    jarvis-daily done jobfinder ok|failed

It asks this computer's Brain (http://JARVIS_HOST:JARVIS_PORT, with JARVIS_TOKEN from .env). When the Brain
does not answer, `claim` exits 0, so the daily scan never depends on Jarvis being up.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final

import httpx

from jarvis.brain.config import ConfigError, Settings

ROOT: Final = Path(__file__).resolve().parents[3]
SKIP: Final = 3
USAGE: Final = "usage: jarvis-daily claim <task> | jarvis-daily done <task> ok|failed"


def run(argv: Sequence[str], http: httpx.Client | None = None, env_file: Path = ROOT / ".env") -> int:
    if len(argv) < 2 or argv[0] not in ("claim", "done") or (argv[0] == "done" and len(argv) < 3):
        print(USAGE, file=sys.stderr)
        return 2
    action, task = argv[0], argv[1]
    try:
        settings = Settings.load(env_file)
    except ConfigError as exc:
        print(f"jarvis-daily: {exc}; running anyway", file=sys.stderr)
        return 0
    url = f"http://{settings.host}:{settings.port}/api/daily/{action}"
    body: dict[str, object] = {"task": task} if action == "claim" else {"task": task, "ok": argv[2] == "ok"}
    client = http or httpx.Client()
    try:
        response = client.post(url, json=body, headers={"Authorization": f"Bearer {settings.token}"}, timeout=90.0)
        data = response.json() if response.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        print("jarvis-daily: the Jarvis Brain did not answer; running anyway", file=sys.stderr)
        return 0
    if action == "done":
        return 0
    if not isinstance(data, dict) or "granted" not in data:
        print(f"jarvis-daily: no claim answer (HTTP {response.status_code}); running anyway", file=sys.stderr)
        return 0
    if data["granted"]:
        return 0
    print(f"jarvis-daily: skipping {task}: {data.get('reason', 'the other computer has it')}")
    return SKIP


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    raise SystemExit(main())
