# Local-first sync between the desktop and the laptop

Status: design decided 29.11.2026. Built 1.12.2026:
- step 1 for conversations (`conversations.py`: ids, origin, tombstones, merge rules);
- step 2 (`jobfinder/sync.py` and `JobStore.sync_export` / `sync_import` in job-finder; Jarvis carries the records
  at `/sync/v1/jobs/{collection}`, page by page, a cursor per collection);
- step 3 (`sync.py`: the listener, the client, the 5-minute loop);
- step 4 (`daily.py`: markers that sync at `/sync/v1/daily`, claims at `/sync/v1/claim`, the Brain's
  `/api/daily/claim` and `/api/daily/done`, the `jarvis-daily` command that job-finder's `daily.cmd` calls, and
  the daily brief going through a claim).
- the run log (`runlog.py`): each line has an `id` and `origin`; each computer sends only its own lines
  (`/sync/v1/runs`, cursor = how many of its own lines were sent), so nothing is ever sent back; lines from
  before ids stay local.
Not yet: the full live test between the two computers (step 5) and step 6. A record pulled from the other computer is sent back once (job-finder rows carry event times, not a
local change mark); the other side merges it as no change, so the cost is one extra copy on the first sync.

## The decision

Jarvis is local-first. The desktop (`desktop-1ebp0hu`, 100.84.238.110) and the laptop (Zenbook, 100.82.64.30)
each run their own full copy: the HUD, Ask Jarvis, job-finder and the daily tasks. Neither is a server, and
neither can assume the other is on. When both are on, they sync over Tailscale. When the other one is off,
sync does nothing and logs nothing worse than a debug line.

This replaces "desktop = Brain" and the N6 backup role (`JARVIS_ROLE=backup`, `JARVIS_PRIMARY_URL`, the
chat import into the desktop). Those go away once sync works.

Decided with the user:

1. **What syncs:** Jarvis data (chats, run history, daily markers) **and** job-finder data (jobs,
   extractions, digest_sent, digest_answers, watchlist_sent, labels).
2. **Daily tasks** (job-finder's scan and Telegram digest, and the Jarvis daily brief): the first computer
   to run them that day runs them, and the other one skips. This needs a shared "already ran today" marker.
3. **Where things listen:** the HUD and `/api` on `127.0.0.1:8700` only. Sync uses a separate listener on the
   Tailscale address only.

## Rules every synced record follows

- Every record has a **unique id** and an **`origin`** (`desktop` or `laptop`, from `JARVIS_ORIGIN` in `.env`).
- Merging is a union by id. A record never has two writers. Where a value can change after creation, a fixed
  rule (below) chooses, so the merge never needs a human.
- Deletes are tombstones (`deleted_at`), so a delete on one side is not undone by the other side's copy.
- Fields that only make sense on one machine are **never synced**: Claude Code `session_id`, `claude_turns`,
  local file paths, logs.

## What syncs, and how each one merges

### Jarvis (`data/`)

| Data | Id | Merge rule |
|---|---|---|
| Conversations (`conversations.json`) | conversation `id` (already a uuid) | union; title and `updated_at` from the newer copy; `deleted_at` wins over everything |
| Turns inside a conversation | new `turn_id` (uuid) + `origin` + `at` | union by `turn_id`, sorted by `at` |
| `reviewed_turns` | per conversation | not a count any more: each turn gets `reviewed: bool`; true wins |
| Run log (`runs.jsonl`) | new `id` (uuid) + `origin` | union; append-only |
| Daily markers (new, `daily.jsonl`) | `(day, task)` | see "Daily tasks" |
| Chat transcripts (`data/chats/*.md`) | not synced | each side rebuilds them from the merged conversations |

Continuing a chat on the other computer: the Claude Code session lives in `~/.claude` on the computer that
started it, so the other one has no session to `--resume`. It starts a new session and puts the turns it has
not seen in front of the request, the same way local-model and imported turns work today (`with_history`).
`session_id` and `claude_turns` are therefore stored per computer and never synced.

Memory review: only the chat's `origin` computer reviews it, so a chat is never reviewed twice. The memory
notes themselves live in the vault, and the vault is synced by Obsidian, not by this.

### job-finder (`data/jobs.db`, `data/labels.jsonl`)

Jarvis never duplicates job-finder's logic, so the merge lives in job-finder (a new `jobfinder sync-export` /
`sync-import` or an importable module). Jarvis only moves the data.

| Table / file | Id | Merge rule |
|---|---|---|
| `jobs` | `key` | `first_seen` = min, `last_seen` = max; `closed_at` from the copy with the newer `last_seen`; text fields from the newer copy; new column `origin` = who saw it first |
| `extractions` | `(key, extractor)` | keep the newer `extracted_at` |
| `digest_sent` | `key` | union; earliest `sent_at` (this is what stops a job being sent twice) |
| `digest_answers` | `key` | newer `answered_at` wins (the user's latest answer) |
| `watchlist_sent` | `sent_at` | union |
| `labels.jsonl` | `(job, labeled_at)` | union |

The `*.backup.db` files are not synced.

## Daily tasks: one run per day

Applies to `job-finder daily` (scan, alerts, extract, digest) and the Jarvis daily brief, each as its own `task`.

A marker record: `{day, task, origin, claimed_at, finished_at, ok}`.

When a computer wants to run a task:

1. If its own merged markers already hold an `ok` run for today, it stops.
2. If the peer is reachable: it runs a sync, then asks the peer to **claim** `(day, task)`. The peer refuses if
   it already has a claim or an `ok` run for that pair. If refused, it stops.
3. If the peer is not reachable (2 s timeout), it runs anyway. Its marker syncs later.
4. Before the digest step it syncs again, so `digest_sent` from the peer is known and no job goes out twice.
5. It writes `finished_at` and `ok`. A failed run (`ok: false`) does not block the other computer, so the
   existing "retry at the next start" behaviour still works.

The one remaining double-send case: both computers start within seconds of each other while unable to reach each
other (Tailscale down on one side). That is accepted.

job-finder's `data\logs\last_run.txt` becomes a cache of "today has an ok marker". `daily.cmd` asks Jarvis
(`jarvis daily-claim jobfinder`) before it starts and reports at the end. If Jarvis is not running, `daily.cmd`
falls back to today's behaviour, so the scan never depends on Jarvis being up.

## Transport

- A second listener in the same process: `JARVIS_SYNC_HOST` = the computer's Tailscale address, port **8710**.
  It serves only `/sync/v1/...`. The HUD listener on 127.0.0.1 never serves sync, and the sync listener never
  serves the HUD or `/api`.
- Auth: `JARVIS_SYNC_TOKEN`, the same random value on both computers, separate from `JARVIS_TOKEN`. Every sync
  route requires it. It is never logged or printed.
- Firewall: inbound 8710 only from 100.64.0.0/10, Private profile (Tailscale). Needs the user's approval.
- If Tailscale has no address yet at logon, the sync listener retries every 30 s. The HUD starts regardless.
- `JARVIS_PEER_URL`: the other computer, for example `http://100.82.64.30:8710` on the desktop.

Routes:

- `GET /sync/v1/hello`: returns `{origin, version}`. The probe.
- `GET /sync/v1/changes?since=<cursor>`: every record changed since the cursor, per collection, plus a new cursor.
  The cursor is the **peer's own** clock, so clock differences between the computers don't matter.
- `POST /sync/v1/changes`: the caller pushes its changes. The receiver merges them with the rules above.
- `POST /sync/v1/claim`: `{day, task, origin}` returns `{granted: bool, holder}`.

Each sync is pull and then push, in batches (job descriptions make `jobs` the biggest collection, about 40 MB
on the first full sync; later syncs carry only what changed).

When it runs: at start, every 5 minutes while the peer is reachable, and before every daily task. A failed probe
is silent. An error after a successful probe (bad token, bad data) is logged once per hour, without data.

## Security

- No unauthenticated route on either listener. The sync token and the API token are different.
- Sync data never leaves the tailnet. No cloud copy.
- Logs carry counts and ids, never chat text, mail or job descriptions.
- Mail content from the daily brief stays out of the memory review (unchanged).
- SSH (key `zenbook-to-desktop`, port 22 from 100.64.0.0/10) is for deploying and admin, not for sync.

## Shared code

Both computers run the same code from git. Each has its own `.env` (never committed):
`JARVIS_ORIGIN`, `JARVIS_HOST=127.0.0.1`, `JARVIS_SYNC_HOST`, `JARVIS_PEER_URL`, `JARVIS_SYNC_TOKEN`, and the
existing keys.

## Build order

1. Ids and `origin` on every Jarvis record, with a one-time migration of today's data (origin `desktop`).
   Unit tests for the merge rules (pure functions, no network).
2. The job-finder merge (export/import with the rules above), with tests on two temporary databases.
3. The sync listener, the client, the probe loop. Tests with an injected transport.
4. Daily claims, and `daily.cmd` asking for them.
5. Live test: both computers on, then the laptop off, then a chat continued on the other side, then one
   daily run with both on (exactly one Telegram message).
6. Remove the backup role (N6) once 5 passes.

## Open points

- The vault: this design assumes Obsidian already syncs it between the two computers. If it doesn't, memory
  written on one side won't reach the other.
- Ollama on the laptop: the local model may be missing there, in which case `local` falls back to haiku (already
  handled).
