# Jarvis

A personal assistant that runs locally on each of the owner's computers (the desktop and the laptop), each a full copy on its own. When both are on they will sync over Tailscale; see [docs/sync.md](docs/sync.md) (designed, not built yet).

The **Brain** is a small FastAPI server on the desktop. It serves a HUD-style web interface (`web/index.html`) and the data behind its panels:

- **Systems:** Tailscale, the SSH server and Ollama on the desktop.
- **Job Finder:** the latest daily run of [job-finder](../job-finder) and the number of open jobs.
- **Decision Inbox:** job-finder matches that have not been answered yet.
- **Roadmap:** the phases of the roadmap note.
- **Ask Jarvis:** questions answered by Claude Code running headless on the desktop, with the owner's Obsidian vault as context. It reads the vault and the code projects and writes only in the vault's `02_Projects/Jarvis/Memory/` folder, whose short memory note goes in front of each new chat. A chat left idle for 30 minutes is reviewed for anything lasting, which goes into that note, and earlier chats are saved as Markdown files Jarvis can search. Each chat keeps its own context, and a quick Haiku call picks Haiku, Sonnet or Opus for each request (`/opus`, `/sonnet` or `/haiku` at the start chooses by hand). `/quick` answers fast (Haiku, low effort) and `/think` thinks hard (Opus, extra-high effort); the question box's picker offers both. Light requests that need no files (rewording, translating, a short message) can go to a local model served by Ollama on the desktop's GPU (`/local`).
- **Team:** on Sonnet or Opus, a request with independent parts is split among two to four subagents running in parallel, each on the model its part needs: scout (Haiku) for lookups, analyst (Sonnet) for most work, expert (Opus) for hard reasoning. Subagents only read. The interface shows who worked on each answer.
- **Telegram:** with a bot of his own (`JARVIS_TELEGRAM_TOKEN`), Jarvis answers you in Telegram from anywhere, in a chat the HUD shows too, and sends his approval requests there with APPROVE and REJECT buttons. He answers only your chat.
- **Equations:** answers with math show it typeset (KaTeX, served by the Brain itself).
- **Phone:** with `tailscale serve --bg 8700` on the desktop (and HTTPS certificates on in the Tailscale admin's DNS page), open `https://<desktop>.<tailnet>.ts.net` on the phone with Tailscale on. Press PAIR in Jarvis on a computer, enter the six-digit code on the phone, then add the page to the home screen. The microphone works there too.
- **Voice:** press the round button left of the input (or Ctrl+Space) and speak, in Hebrew or English (HE/EN). Asked by voice, Jarvis also answers aloud; VOICE mutes him and Escape stops him. It uses the browser's speech services (Edge or Chrome).
- **Hands-free:** turn on EARS and say "Hey Jarvis", then your question: the Brain hears the wake word on the computer itself (openWakeWord, nothing leaves the computer until it fires), records until you stop talking, and the answer comes aloud. After he answers you can go on without the wake word for about six seconds; he does not listen to himself while speaking. The microphone is open only while a Jarvis window is open (the tray is enough) and EARS is on. `JARVIS_EARS=0` turns it off.
- **Web:** Jarvis and his team search the web and read pages, and name their sources. Start a request with `/team` to make Opus split it among the team even when it would not on its own.
- **Browser:** where changes are on, Jarvis has his own Edge window (a separate profile in `data/browser-profile`) to open pages, read them, take screenshots, and click, type, choose and press keys. He reads without asking; every click, typed text, choice or key waits for your APPROVE, with a summary the Brain takes from the page itself (which site, which button or field, what text). He never types into password, card or code fields: you fill those in the window yourself, and sign-ins in that profile are yours. The window closes after ten minutes unused. `JARVIS_BROWSER=0` turns it off; `JARVIS_BROWSER_HEADLESS=1` hides the window.
- **Deep research:** start a request with `/research` (or pick RESEARCH): Opus splits the question into three to five parts, the team searches them in parallel and reads the sources themselves, and the result is a report with a bottom line, a comparison table and numbered sources, saved as an artifact. It runs in the background (up to an hour); the answer also comes to Telegram.
- **Gemini:** with Antigravity CLI (`agy`) installed and logged in to a Google AI Pro account, Jarvis also uses Gemini 4 and Gemini Flash, read-only: Claude asks Gemini for parts that suit it (long documents, PDFs, a second opinion), and a whole request can go to Gemini (`/gemini`, or the router's choice).
- **Skills:** Jarvis uses the skills installed for Claude Code plus his own, which he writes as notes in the vault (`02_Projects/Jarvis/Skills/<name>/SKILL.md`) when a kind of task will come back; you can read and edit them in Obsidian.
- **Artifacts:** answers that work better as a page (a report, a table, a chart, a small tool) become artifacts on the desktop, listed in the ARTIFACTS panel and opened in a sandboxed window; Jarvis updates them in place.
- **Word, Excel, PowerPoint and PDF:** ask for a file and Jarvis makes it: a report or summary as Word, a budget or table as Excel (with real numbers and formulas), slides as PowerPoint, or a PDF (with typeset equations). Hebrew is right to left. The answer has a download button, and on the computer itself OPEN opens it in Office; on Telegram the file itself arrives.
- **Changes, with approval:** on the desktop Jarvis can also edit notes and code and run commands when asked, but every change outside his memory waits: the interface shows what he wants to change, with APPROVE and REJECT, and a rejected or unanswered change is not made. `JARVIS_CHANGES=0` turns this off.
- **A Windows app:** `app/` wraps the HUD in its own window (Tauri). It starts the Brain when needed, signs in by itself, lives in the tray when closed, opens an ask box from anywhere with Ctrl+Alt+J, and shows Windows notifications for answers and approvals. Build it with `npm install` and `npx tauri build` in `app/`, then run the installer it makes.
- **Your accounts and plans:** he reads your Gmail, Google Calendar and Claude Docs (and Spotify) through your claude.ai connectors; sending, creating or changing anything there asks you first. Your study plan is a live page in the ARTIFACTS panel: its data is a vault file that he updates when you ask and that you tick off on the page. Your training plan stays a Claude Doc, which he reads and edits (each edit with your approval).
- **Daily driver:** up to three chats work at once, and STOP (or `/stop` on Telegram) ends a request. You see the answer as it is written and which tool he is using; the Systems panel shows how much of Claude's 5-hour window is used. Attach files with 📎, paste or drop (or send a photo or document on Telegram). `/folder <path>` gives a chat a working folder, like an assignment's; `/trust` lets him edit inside it and run build and test commands (python, uv, pytest, xelatex, jupyter, git commit) without asking, and `/untrust` undoes it.
- **Routines and background jobs:** ask him to remind you or to do something at a time ("every Sunday at 9 plan my week", "remind me on Thursday at 10 to call Uri"); it reaches you on Telegram, once, from whichever computer is on. `/routines` on Telegram lists them with cancel buttons. Start a request with `/bg` for a long job: he answers at once and messages you when it's done.
- **Keeps himself running:** a message on Telegram when something breaks (sync, the daily run, Claude's login) and when it is fixed; when Claude's usage limit is reached he answers with Gemini or the local model until it resets; new commits on his branch are pulled, tested and run by themselves (`JARVIS_AUTOUPDATE=0` turns that off); and a separate task (`scripts\register_watchdog.ps1`) restarts the Brain if it stops answering.
- **Tools he makes himself:** Jarvis can write MCP servers for himself in the vault (`02_Projects/Jarvis/MCPs/<name>`). One runs only after you approve its code, and only in that version: a later edit waits for a new approval. Tools that change anything ask you every time. Secrets go in `data/mcp-secrets/<name>.env`; `/mcps` on Telegram lists them.
- **Daily brief:** every morning (`BRIEF_TIME`, or the first chance after it) Claude summarizes today's and tomorrow's calendar and the last day's mail, sends it to Telegram and keeps it as a chat to ask about. Mail is read over IMAP with an app password and never marked as read; calendars come from their secret iCal addresses. The BRIEF button writes one now.
- **Backup:** while the desktop is off, the same server runs on the laptop (`JARVIS_ROLE=backup`, on 127.0.0.1) and answers through Claude only, with no job-finder data and memory read-only. The page tries the desktop first and switches by itself; when the desktop is back, the backup's chats move there and are reviewed for memory.

## Run

```
uv sync
cp .env.example .env    # then set JARVIS_TOKEN to a long random value
claude setup-token      # and put the token in .env as CLAUDE_CODE_OAUTH_TOKEN
uv run jarvis-brain
```

The server listens on `JARVIS_HOST` (127.0.0.1 on the desktop) plus any `JARVIS_EXTRA_HOSTS` (the desktop's Tailscale address, so the laptop and phone reach it; allow the port only from 100.64.0.0/10), and every `/api` call needs `Authorization: Bearer <JARVIS_TOKEN>`. Once local-first sync ([docs/sync.md](docs/sync.md)) is built, the HUD becomes local to each computer (127.0.0.1 only). The page asks for the token once and keeps it in the browser. A browser can open it as an app (Edge or Chrome: `--app=http://127.0.0.1:8700/`, or "Install app").

To start the Brain at logon and restart it if it stops, run `scripts/register_task.ps1` once. It registers `scripts/brain.ps1` as the `Jarvis Brain` scheduled task (log in `data/brain.log`). After an update, `scripts/restart_brain.ps1` restarts it cleanly.

`scripts/make_shortcut.ps1` puts a Jarvis shortcut on the desktop and in the Start menu. Opening it starts the Brain if it is not running, then opens Jarvis as an app window.

### The laptop backup

Clone `jarvis` and `job-finder` side by side on the laptop, install `uv` and Claude Code, make sure `ssh <desktop>` works, then run from the jarvis checkout:

```
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\setup_backup.ps1 -Desktop <ssh host> -VaultDir <vault folder>
```

It copies the two tokens from the desktop's `.env` over SSH without printing them, writes the backup `.env`, registers the logon task and adds a Jarvis shortcut that opens `http://127.0.0.1:8700/`.

## Develop

```
uv run pytest
uv run mypy
```
