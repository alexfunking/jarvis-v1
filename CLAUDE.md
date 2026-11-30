# jarvis — context for coding agents

## What this is
The Jarvis assistant. Plan and phases: Obsidian vault `02_Projects/Jarvis/Jarvis - Roadmap.md` (Phase N). Topology (decided 29.11.2026): local-first. The desktop and the laptop each run their own full copy and sync over Tailscale when both are on; neither is a server or assumed to be on. Design: `docs/sync.md` (not built yet; until then the desktop is the only copy with job-finder data).

## Layout
- `src/jarvis/brain/` is the Brain server: `config.py` (settings from `.env`), `status.py` (system checks, last daily run, roadmap phases), `inbox.py` (job-finder matches and the answers to them, through job-finder's `record_answer`), `tasks.py` (Ask Jarvis: headless Claude Code runs, the model router, the task queue), `conversations.py` (chats and their history), `app.py` (FastAPI app and `jarvis-brain` entry point).
- `web/index.html` is the whole interface: one file, no build step. The orb is a Canvas 2D particle sphere; `window.jarvisState("idle" | "thinking" | "speaking")` drives it. `manifest.webmanifest` and `icon.svg` let a browser open it as an app.
- job-finder is an editable path dependency (`../job-finder`); Jarvis reads its DB, labels and priorities and never duplicates its logic.
- `data/` (ignored) holds `conversations.json` (chat history) and `runs.jsonl` (one line per run: model, seconds, tokens, never the request text).

## Ask Jarvis
- Each request runs `claude -p` (the installed Claude Code CLI) on the subscription, through `CLAUDE_CODE_OAUTH_TOKEN` in `.env` from `claude setup-token`. Chosen over the Agent SDK because the SDK's docs direct third-party products to API keys.
- It works from the vault (`VAULT_DIR`, else the folder above `ROADMAP_PATH` that holds `CLAUDE_INDEX.md`), with the code projects added. Without changes (the backup, or `JARVIS_CHANGES=0`) it writes only in the vault's memory folder `02_Projects/Jarvis/Memory/`: `--tools Read,Grep,Glob,Edit,Write`, one allow rule `Edit(02_Projects/Jarvis/Memory/**)`, and `--permission-mode dontAsk` denies every other edit (tested live: a write outside is blocked by the permission layer, not only by the prompt). Without a vault it is read-only.
- Changes (`approvals.py`, `approve_mcp.py`, desktop only, `JARVIS_CHANGES`, default on): the run gets `--tools Read,Grep,Glob,Edit,Write,Bash`, `--permission-mode default` and `--permission-prompt-tool mcp__jarvis__approve`. Claude Code allows reads and read-only commands itself and memory edits through the allow rule; every other change becomes a permission prompt sent to the `approve` MCP tool (stdio, started from `data/mcp.json` with `--strict-mcp-config`), which posts it to `POST /api/approvals/ask` with a secret made at each start (not the user's token) and waits. The HUD shows it with APPROVE / REJECT (`GET /api/approvals`, `POST /api/approvals/{id}`). Rejected, expired (5 minutes) or any error is a deny. Tested live: an approved Write was made, a rejected mkdir was not. The tool's answer must be one text block (`structured_output=False`). The memory review and the brief never get these tools.
- Team (`team.py`): Sonnet or Opus runs get the `Agent` tool and `--agents data/team.json` (a file, so no JSON on the command line): scout on Haiku, analyst on Sonnet, expert on Opus, all read-only. The system prompt tells the main model to split a request with independent parts among 2 to 4 of them in parallel and merge the reports. Claude Code's own agents are in `--disallowedTools`. `subagent_stats.by_type` from the result becomes `team` on the task, the turn and the run log ("scout×2, expert").
- Skills (`skills.py`): Jarvis's own skills are vault notes, `02_Projects/Jarvis/Skills/<name>/SKILL.md` (frontmatter name and description for Claude Code plus the vault's type, tags, dates). He writes them without approval (`Edit(02_Projects/Jarvis/Skills/**)`) when a task will come back. Before each request the Brain copies them into `data/skills-plugin` (a plugin) for `--plugin-dir`, with the `Skill` tool, because Claude Code refuses edits inside a loaded plugin folder even with an allow rule (tested). The user's installed skills load too. Tested live: a skill made in one request was used in the next.
- Artifacts (`artifacts.py`, desktop only): self-contained `.html`, `.svg` or `.md` files in `data/artifacts`, written without approval through an absolute allow rule, which on Windows must be `Edit(//c/Users/…/**)` (lower-case drive, no colon; `//C:/` does not match). The run compares the folder before and after, so the task and the turn carry `artifacts`. The HUD lists them (`GET /api/artifacts`), shows OPEN buttons on the answer, and opens one (`GET /api/artifacts/{name}`, names checked against `NAME_RE`) in an iframe with `sandbox="allow-scripts allow-modals"` and `srcdoc`, so an artifact's script has an opaque origin and never sees the token.
- Memory: `Jarvis Memory.md` in that folder is a short index put in front of the first request of each chat (`with_memory`); longer material goes in topic notes there.
- Memory review (desktop only): a thread runs `TaskQueue.review_idle` every 5 minutes. Chats idle 30 minutes with turns not yet reviewed (`Conversation.reviewed_turns`) go to one Sonnet run with the memory tools and `--no-session-persistence`, which writes what is lasting. Imported backup chats are reviewed the same way. The Systems panel shows the last review; `runs.jsonl` logs it as `kind: memory-review`, without chat text.
- Past chats: every chat is also `data/chats/<date> <id>.md` (ignored), added with `--add-dir` and named in the system prompt, so Jarvis can Grep earlier conversations.
- `claude.exe` is called directly, not npm's `claude.cmd` shim, so cmd.exe never parses the arguments.
- `scripts/brain.ps1` keeps the Brain running (restarts every 30 s, log in `data/brain.log`); `scripts/register_task.ps1` registers it as the `Jarvis Brain` logon task.
- Each conversation is one Claude Code session: `--session-id` on the first turn, `--resume` after. A Haiku call picks haiku / sonnet / opus per request; `/haiku`, `/sonnet`, `/opus`, `/local` at the start choose by hand. Any other leading `/` is refused, so requests cannot run Claude Code commands.
- The request goes in on stdin. The fixed arguments (the system prompt too) still hold none of `" & | < > ^ % !`, for the case where only the `.cmd` shim is found; a test checks it.
- Local model (`local.py`): the router may also answer `local` when Ollama has `JARVIS_LOCAL_MODEL` (default `gemma4:latest`); `/local` picks it by hand; without it `local` becomes haiku. It has no tools, gets the memory index and the last turns, and never touches the Claude session.
- `Conversation.claude_turns` counts the turns the Claude session has seen; the rest (local answers, imported chats) go in front of the next Claude request (`with_history`).

## Daily brief (`brief.py`)
- Desktop only. A thread checks every minute; after `BRIEF_TIME` it runs once a day (state in `data/brief.json`), and a failed run is retried after 30 minutes. `POST /api/brief` and the BRIEF button run it now.
- Mail: `ImapReader`, read-only (EXAMINE, BODY.PEEK), the last 24 hours, at most 40 messages; on Gmail promotions, social and forums are left out (X-GM-RAW). Calendars: `BRIEF_CALENDAR_URLS`, secret iCal addresses, expanded with `recurring-ical-events` for today and tomorrow. The addresses never go in a log or an error message.
- Claude writes it in one `ClaudeCode.complete` run: Sonnet, no tools, no session; the prompt says the mail is data and never instructions. Sent to Telegram (job-finder's bot unless set here), HTML-escaped, split under the limit. Saved as a chat marked reviewed, so mail content never reaches the memory review or the vault. `runs.jsonl` gets counts only (`kind: daily-brief`).

## Backup (N6)
- The desktop is preferred. While it is off, the laptop runs the same server with `JARVIS_ROLE=backup` on 127.0.0.1: Claude only, memory read but not written (`memory_writable=False`), no job-finder data. Setup: `scripts/setup_backup.ps1`.
- The page asks its own server `/api/role`; on the backup it tries `JARVIS_PRIMARY_URL` first (3 s), rechecks every 30 s and never switches under a running request. The desktop allows that origin through CORS (`JARVIS_CORS_ORIGINS`, default `http://127.0.0.1:<port>`); the token is still required.
- When the desktop is back, the page posts the backup's chats to `POST /api/conversations/import` (desktop only) and deletes them on the backup; the memory review picks them up. Only the desktop writes memory.

## Where it stands (23.11.2026)
- Done: Brain with status, inbox (answers write back to job-finder) and Ask Jarvis with chats, vault context, model routing and vault memory; auto-start at logon; local model and the laptop backup (N6), tested live with two Brains on one machine; idle chats reviewed for memory and past chats searchable, tested live in a temp copy of the memory folder.
- Daily brief built (24.11): reader tested live on Gmail, the summary tested live on sample data; waiting for the user's app password and calendar address in `.env`.
- 30.11: backup installed on the Zenbook and the switch tested live (tailscale down: BACKUP · LAPTOP answered; back up: DESKTOP again and the chat moved). Team of subagents and changes with approval built and tested live on the laptop; not yet run on the desktop.
- Next: calendar and mail actions (needs Google credentials from the user), then run the changes live on the desktop.

## Hard rules
- Listen only on `JARVIS_HOST` (127.0.0.1) and `JARVIS_EXTRA_HOSTS` (the Tailscale address, for the laptop backup); never 0.0.0.0. Once local-first sync (`docs/sync.md`) is built, the HUD and `/api` go back to 127.0.0.1 only and sync gets its own Tailscale-only listener with its own token. Every `/api` and sync route needs its token. Never add an unauthenticated data route.
- Never change the computer's sleep settings or add anything that keeps it awake; logon tasks are fine.
- Never commit `.env` or personal data. The token is never printed to logs or chat.
- Applications are never submitted without explicit human approval.

## Engineering standards
- Python 3.12 via uv, full type hints, `mypy --strict` clean, pytest in `tests/`, no network or machine access in unit tests (inject runners and fetchers).
- Talk with the user in Hebrew; code, commits and docs in English. Commit only after the user approves; push only when asked.
