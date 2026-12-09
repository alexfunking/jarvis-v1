"""Secret intake: the user pastes a token into a request and Jarvis files it where it belongs, without the token
ever being part of the chat.

`TaskQueue.submit` runs every request through `SecretInbox.scrub` first: anything that looks like a token or a
`NAME=value` secret is cut out and kept in `data/secret-inbox.json` (this computer only, never synced, never in
the vault), and the request becomes "[secret 1: Telegram bot token]" plus a note. So the chat history, the chat
transcripts, the run log and the memory review never see the value, and neither does the model. The model then
calls the `place_secret` tool (slot, target, key); the Brain writes `KEY=value` into the target's env file and
drops the slot. Targets are a fixed list (the Brain's `.env`, job-finder's `.env`, `data/mcp-secrets/<name>.env`),
never a path the model makes up. A slot unused after 30 minutes is forgotten.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

SLOT_SECONDS: Final = 30 * 60
KEY_RE: Final = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
MCP_NAME_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")

# (kind, pattern). The whole match is the secret, except for NAME=value lines, where it is the value (group 1).
PATTERNS: Final = tuple((kind, re.compile(pattern)) for kind, pattern in (
    ("Claude token", r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    ("Telegram bot token", r"\b\d{8,11}:[A-Za-z0-9_\-]{34,36}\b"),
    ("GitHub token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    ("Google API key", r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    ("OpenAI-style key", r"\bsk-[A-Za-z0-9]{32,}\b"),
    ("Slack token", r"\bxox[abprs]-[A-Za-z0-9\-]{10,}\b"),
    ("secret value", r"(?im)^[ \t]*[A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|API_KEY|APIKEY|KEY)[ \t]*[=:][ \t]*"
                     r"[\"']?([^\s\"']{12,})[\"']?[ \t]*$"),
))


def scrub_text(text: str, take: Callable[[str, str], str]) -> str:
    """`text` with each secret replaced by the placeholder `take(kind, value)` returns."""
    spans: list[tuple[int, int, str, str]] = []
    for kind, pattern in PATTERNS:
        for match in pattern.finditer(text):
            group = 1 if pattern.groups else 0
            spans.append((match.start(group), match.end(group), kind, match.group(group)))
    spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    out: list[str] = []
    cursor = 0
    for start, end, kind, value in spans:
        if start < cursor:
            continue  # inside one already taken
        out.append(text[cursor:start])
        out.append(take(kind, value))
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


class SecretInbox:
    def __init__(self, data_dir: Path, targets: dict[str, Path], clock: Callable[[], float] = time.time) -> None:
        self.path = data_dir / "secret-inbox.json"
        self.mcp_dir = data_dir / "mcp-secrets"
        self.targets = dict(targets)  # name -> env file
        self._clock = clock
        self._lock = threading.Lock()

    # ---- taking secrets out of a request -------------------------------------------------------------------
    def scrub(self, prompt: str) -> str:
        found: list[tuple[int, str]] = []

        def take(kind: str, value: str) -> str:
            slot = self._store(kind, value)
            found.append((slot, kind))
            return f"[secret {slot}: {kind}]"

        clean = scrub_text(prompt, take)
        if not found:
            return prompt
        listing = "; ".join(f"slot {slot} ({kind})" for slot, kind in found)
        return (f"{clean}\n\n[Brain: this message held {len(found)} secret value(s), cut out so they are not in the "
                f"chat: {listing}. Do not ask the user to paste it again. File each one where it belongs with the "
                f"place_secret tool (targets: {', '.join(self.target_names())}), then say only where it went.]")

    def target_names(self) -> list[str]:
        names = sorted(self.targets)
        if self.mcp_dir.parent.is_dir():
            names += ["mcp:<server name>"]
        return names

    def _load(self) -> dict[str, dict[str, object]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        now = self._clock()
        return {k: v for k, v in data.items() if isinstance(v, dict) and float(str(v.get("at", 0))) + SLOT_SECONDS > now}

    def _save(self, slots: dict[str, dict[str, object]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(slots), encoding="utf-8")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def _store(self, kind: str, value: str) -> int:
        with self._lock:
            slots = self._load()
            slot = max((int(k) for k in slots), default=0) + 1
            slots[str(slot)] = {"kind": kind, "value": value, "at": self._clock()}
            self._save(slots)
            return slot

    # ---- the place_secret tool ---------------------------------------------------------------------------
    def place(self, slot: int, target: str, key: str) -> str:
        """Write the slot's value as `key` into the target's env file; a sentence for Jarvis, never the value."""
        if not KEY_RE.match(key):
            return "The key must be UPPER_SNAKE_CASE, like JARVIS_TELEGRAM_TOKEN. Nothing was written."
        path = self._target_path(target)
        if path is None:
            return f"Unknown target. Use one of: {', '.join(self.target_names())}. Nothing was written."
        with self._lock:
            slots = self._load()
            item = slots.get(str(slot))
            if item is None:
                return f"No secret in slot {slot} (it may have expired after 30 minutes). Ask the user to paste it again."
            value = str(item["value"])
            if "\n" in value or "\r" in value:
                return "That value spans lines, so it was not written."
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
            replaced = False
            for i, line in enumerate(lines):
                if re.match(rf"^\s*{re.escape(key)}\s*=", line):
                    lines[i], replaced = f"{key}={value}", True
            if not replaced:
                lines.append(f"{key}={value}")
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            del slots[str(slot)]
            self._save(slots)
        verb = "replaced in" if replaced else "added to"
        return (f"{key} {verb} {target} ({path.name}); the value is not shown here. The Brain reads it at its next "
                f"start, so tell the user to restart the Brain.")

    def _target_path(self, target: str) -> Path | None:
        if target in self.targets:
            return self.targets[target]
        if target.startswith("mcp:") and MCP_NAME_RE.match(target[4:]):
            return self.mcp_dir / f"{target[4:]}.env"
        return None
