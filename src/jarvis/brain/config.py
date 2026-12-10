"""Settings from the environment, with `.env` as a fallback. The token never has a default."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

DEFAULT_PORT = 8700


class ConfigError(Exception):
    """A required setting is missing or malformed."""


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=value lines; blank lines and `#` comments are skipped, surrounding quotes removed."""
    if not path.exists():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    host: str
    port: int
    jobfinder_dir: Path
    roadmap_path: Path | None
    claude_oauth_token: str = ""  # from `claude setup-token`; empty means the CLI's own login
    vault_dir: Path | None = None  # the Obsidian vault Jarvis reads; the folder that holds CLAUDE_INDEX.md
    role: str = "desktop"  # "desktop" (the main Brain) or "backup" (the laptop, used while the desktop is off)
    # The desktop Brain the page tries first. Set on the backup, and on a laptop with its own full copy that should
    # hand work to the desktop (its local model, job-finder, chats) while the desktop answers.
    primary_url: str = ""
    cors_origins: tuple[str, ...] = ()  # on the desktop: pages allowed to call it from another origin
    # More addresses to listen on, like the desktop's Tailscale IP so the laptop reaches it while the HUD
    # itself stays on JARVIS_HOST (127.0.0.1). Until local-first sync is built (docs/sync.md).
    extra_hosts: tuple[str, ...] = ()
    local_model: str = ""  # the Ollama model(s) for requests with no tools, best first; empty turns it off
    local_tier: str = "light"  # JARVIS_LOCAL_TIER: "strong" (the desktop's GPU) also gives it general questions
    local_on_battery: bool = False  # JARVIS_LOCAL_ON_BATTERY: run the local model on battery too (it drains it fast)
    data_dir: Path = Path("data")  # chats and the run log
    # The daily brief. Mail: an IMAP account with an app password, read only. Calendars: secret iCal addresses.
    brief_email_account: str = ""
    brief_email_password: str = ""
    brief_imap_host: str = "imap.gmail.com"
    brief_calendar_urls: tuple[str, ...] = ()
    brief_time: str = "07:30"
    # Telegram, for the brief; taken from job-finder's .env when not set here.
    telegram_token: str = ""
    telegram_chat_id: str = ""
    # Changes: on the desktop Jarvis may edit files and run commands, each one only after the user approves it
    # in the interface (approvals.py). JARVIS_CHANGES=0 turns it off; the backup never changes anything.
    changes: bool = False
    # Gemini through Antigravity CLI (gemini.py), used when agy is installed and logged in. JARVIS_GEMINI=0 turns
    # it off.
    gemini: bool = True
    web: bool = True  # WebSearch and WebFetch for chat requests and the team; JARVIS_WEB=0 turns them off
    # Sync with the other computer (sync.py, docs/sync.md). On only with all of JARVIS_SYNC_HOST (this computer's
    # Tailscale address), JARVIS_PEER_URL and JARVIS_SYNC_TOKEN set.
    origin: str = "desktop"  # JARVIS_ORIGIN: desktop or laptop, on every record this computer makes
    sync_host: str = ""
    sync_port: int = 8710
    peer_url: str = ""
    sync_token: str = ""

    # Jarvis's own Telegram bot (telegram_channel.py), separate from job-finder's; it answers this chat only.
    jarvis_telegram_token: str = ""
    jarvis_telegram_chat_id: str = ""
    # Self-update from the branch this checkout follows (updater.py); JARVIS_AUTOUPDATE=0 turns it off.
    autoupdate: bool = True
    # The claude.ai connectors (connectors.py): chat requests use the CLI's own sign-in. JARVIS_CONNECTORS=0 off.
    connectors: bool = True
    # Spoken answers with neural voices (tts.py); JARVIS_TTS=0 leaves them to the browser's own voices.
    tts: bool = True
    voice_en: str = "en-US-AndrewNeural"
    voice_he: str = "he-IL-AvriNeural"
    # Hands-free voice, "Hey Jarvis" heard by the Brain (ears.py); JARVIS_EARS=0 turns it off.
    ears: bool = True
    # The vault, shared by both computers through its git remote, is synced by the Brain every few minutes
    # (vault_sync.py): commit, fetch, merge, push. JARVIS_VAULT_SYNC=0 turns it off.
    vault_sync: bool = True
    # While a request is queued, running or waiting for an approval, the computer does not sleep (power.py); the
    # screen still turns off. JARVIS_KEEP_AWAKE=0 turns it off.
    keep_awake: bool = True
    # Speech to text on this computer (local_speech.py): faster-whisper on the CPU. JARVIS_STT=gemini keeps
    # Gemini; JARVIS_STT_MODEL picks the Whisper size (base: about 0.7 s a clip; small: about 2 s, a bit better).
    stt_local: bool = True
    stt_model: str = "base"
    # A browser for Jarvis (browser.py): Edge with its own profile; JARVIS_BROWSER=0 turns it off, and
    # JARVIS_BROWSER_HEADLESS=1 keeps its window hidden.
    browser: bool = True
    browser_headless: bool = False
    # A beta Brain (scripts/beta.ps1, JARVIS_BETA=1): a test copy next to the real one. It reaches nobody and
    # writes nothing outside its own data folder: no Telegram, brief, sync, routines, watchdog, memory review,
    # self-update, microphone or browser, and the vault is read-only to it.
    beta: bool = False

    @property
    def sync(self) -> bool:
        return bool(self.sync_host and self.peer_url and self.sync_token)

    @property
    def backup(self) -> bool:
        return self.role == "backup"

    @classmethod
    def load(cls, env_file: Path, environ: Mapping[str, str] = os.environ) -> Settings:
        file_values = read_env_file(env_file)

        def get(name: str) -> str:
            return (environ.get(name) or file_values.get(name) or "").strip()

        token = get("JARVIS_TOKEN")
        if len(token) < 24:
            raise ConfigError("JARVIS_TOKEN must be set to a random value of at least 24 characters")
        host = get("JARVIS_HOST") or "127.0.0.1"
        port_text = get("JARVIS_PORT") or str(DEFAULT_PORT)
        if not port_text.isdigit():
            raise ConfigError(f"JARVIS_PORT must be a number, got {port_text!r}")
        base = env_file.parent
        jobfinder_dir = Path(get("JOBFINDER_DIR") or "../job-finder")
        roadmap = get("ROADMAP_PATH")
        vault = get("VAULT_DIR")
        vault_dir = Path(vault).expanduser() if vault else _vault_above(Path(roadmap)) if roadmap else None
        role = get("JARVIS_ROLE") or "desktop"
        if role not in ("desktop", "backup"):
            raise ConfigError(f"JARVIS_ROLE must be desktop or backup, got {role!r}")
        primary_url = get("JARVIS_PRIMARY_URL").rstrip("/")
        if (role == "backup" or primary_url) and not primary_url.startswith("http://"):
            raise ConfigError("JARVIS_PRIMARY_URL must be the desktop Brain, like http://100.x.y.z:8700")
        # The backup page on the laptop (http://127.0.0.1:<port>) calls the desktop from its own origin.
        origins = get("JARVIS_CORS_ORIGINS") or f"http://127.0.0.1:{port_text},http://localhost:{port_text}"
        local_model = get("JARVIS_LOCAL_MODEL") or "gemma4:latest"
        local_tier = (get("JARVIS_LOCAL_TIER") or "light").lower()
        if local_tier not in ("light", "strong"):
            raise ConfigError(f"JARVIS_LOCAL_TIER must be light or strong, got {local_tier!r}")
        jobfinder_path = jobfinder_dir if jobfinder_dir.is_absolute() else (base / jobfinder_dir).resolve()
        jobfinder_env = read_env_file(jobfinder_path / ".env")
        origin = get("JARVIS_ORIGIN") or ("laptop" if role == "backup" else "desktop")
        if origin not in ("desktop", "laptop"):
            raise ConfigError(f"JARVIS_ORIGIN must be desktop or laptop, got {origin!r}")
        sync_host, sync_token = get("JARVIS_SYNC_HOST"), get("JARVIS_SYNC_TOKEN")
        if sync_host in ("0.0.0.0", "::"):
            raise ConfigError("JARVIS_SYNC_HOST must be this computer's Tailscale address, never all addresses")
        if sync_token and len(sync_token) < 24:
            raise ConfigError("JARVIS_SYNC_TOKEN must be a random value of at least 24 characters")
        if sync_token and sync_token == token:
            raise ConfigError("JARVIS_SYNC_TOKEN must differ from JARVIS_TOKEN")
        sync_port_text = get("JARVIS_SYNC_PORT") or "8710"
        if not sync_port_text.isdigit():
            raise ConfigError(f"JARVIS_SYNC_PORT must be a number, got {sync_port_text!r}")
        jarvis_bot = get("JARVIS_TELEGRAM_TOKEN")
        if jarvis_bot and jarvis_bot == (get("TELEGRAM_BOT_TOKEN") or jobfinder_env.get("TELEGRAM_BOT_TOKEN", "")):
            raise ConfigError("JARVIS_TELEGRAM_TOKEN must be a bot of its own: job-finder reads its bot's updates "
                              "for the digest buttons, and a bot's updates go to one reader only")
        brief_time = get("BRIEF_TIME") or "07:30"
        if not re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", brief_time):
            raise ConfigError(f"BRIEF_TIME must look like 07:30, got {brief_time!r}")
        beta = (get("JARVIS_BETA") or "0").lower() in ("1", "on", "true", "yes")
        if beta and role != "desktop":
            raise ConfigError("JARVIS_BETA runs only as a desktop copy, never as the backup")
        if beta and int(port_text) == DEFAULT_PORT:
            raise ConfigError(f"a beta Brain needs its own JARVIS_PORT, not the real one ({DEFAULT_PORT})")
        settings = cls(
            token=token,
            host=host,
            port=int(port_text),
            jobfinder_dir=jobfinder_dir if jobfinder_dir.is_absolute() else (base / jobfinder_dir).resolve(),
            roadmap_path=Path(roadmap).expanduser() if roadmap else None,
            claude_oauth_token=get("CLAUDE_CODE_OAUTH_TOKEN"),
            vault_dir=vault_dir,
            role=role,
            primary_url=primary_url,
            extra_hosts=tuple(h.strip() for h in get("JARVIS_EXTRA_HOSTS").split(",")
                              if h.strip() and h.strip() != host),
            cors_origins=tuple(o.strip().rstrip("/") for o in origins.split(",") if o.strip()) if role == "desktop"
            else (),
            local_on_battery=(get("JARVIS_LOCAL_ON_BATTERY") or "0").lower() in ("1", "on", "true", "yes"),
            local_model="" if role == "backup" or local_model.lower() == "off" else local_model,
            local_tier=local_tier,
            data_dir=(base / Path(get("JARVIS_DATA_DIR") or "data")).resolve(),
            brief_email_account=get("BRIEF_EMAIL_ACCOUNT"),
            brief_email_password=get("BRIEF_EMAIL_APP_PASSWORD").replace(" ", ""),
            brief_imap_host=get("BRIEF_IMAP_HOST") or "imap.gmail.com",
            brief_calendar_urls=tuple(u.strip() for u in get("BRIEF_CALENDAR_URLS").split(",") if u.strip()),
            brief_time=brief_time,
            telegram_token=get("TELEGRAM_BOT_TOKEN") or jobfinder_env.get("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=get("TELEGRAM_CHAT_ID") or jobfinder_env.get("TELEGRAM_CHAT_ID", ""),
            changes=role == "desktop" and (get("JARVIS_CHANGES") or "1").lower() not in ("0", "off", "false", "no"),
            gemini=(get("JARVIS_GEMINI") or "1").lower() not in ("0", "off", "false", "no"),
            web=(get("JARVIS_WEB") or "1").lower() not in ("0", "off", "false", "no"),
            autoupdate=(get("JARVIS_AUTOUPDATE") or "1").lower() not in ("0", "off", "false", "no"),
            tts=(get("JARVIS_TTS") or "1").lower() not in ("0", "off", "false", "no"),
            ears=(get("JARVIS_EARS") or "1").lower() not in ("0", "off", "false", "no"),
            vault_sync=(get("JARVIS_VAULT_SYNC") or "1").lower() not in ("0", "off", "false", "no"),
            keep_awake=(get("JARVIS_KEEP_AWAKE") or "1").lower() not in ("0", "off", "false", "no"),
            stt_local=(get("JARVIS_STT") or "local").lower() != "gemini",
            stt_model=get("JARVIS_STT_MODEL") or "base",
            browser=(get("JARVIS_BROWSER") or "1").lower() not in ("0", "off", "false", "no"),
            browser_headless=(get("JARVIS_BROWSER_HEADLESS") or "0").lower() in ("1", "on", "true", "yes"),
            voice_en=get("JARVIS_VOICE_EN") or "en-US-AndrewNeural",
            voice_he=get("JARVIS_VOICE_HE") or "he-IL-AvriNeural",
            connectors=role != "backup"
            and (get("JARVIS_CONNECTORS") or "1").lower() not in ("0", "off", "false", "no"),
            origin=origin,
            sync_host=sync_host,
            sync_port=int(sync_port_text),
            peer_url=get("JARVIS_PEER_URL").rstrip("/"),
            sync_token=sync_token,
            jarvis_telegram_token=jarvis_bot,
            jarvis_telegram_chat_id=get("JARVIS_TELEGRAM_CHAT_ID") or get("TELEGRAM_CHAT_ID")
            or jobfinder_env.get("TELEGRAM_CHAT_ID", ""),
        )
        if not beta:
            return settings
        # Everything that reaches outside the beta's own data folder is off.
        return replace(settings, beta=True, autoupdate=False, ears=False, browser=False, extra_hosts=(),
                       sync_host="", peer_url="", sync_token="", jarvis_telegram_token="", telegram_token="",
                       brief_email_account="", brief_email_password="", brief_calendar_urls=())


def _vault_above(note: Path) -> Path | None:
    """The nearest folder above a vault note that holds CLAUDE_INDEX.md."""
    return next((folder for folder in note.expanduser().parents if (folder / "CLAUDE_INDEX.md").exists()), None)
