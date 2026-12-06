"""Jarvis's spoken voice: neural voices from Microsoft's Edge "Read aloud" service, through edge-tts.

The app runs the HUD in WebView2, whose speechSynthesis has only Windows' old voices (Edge's natural ones are
Edge-only), so the Brain makes the audio instead: `POST /api/speak` turns a sentence or two into MP3 with a male
neural voice, Avri for Hebrew and Andrew for English unless `.env` names others (JARVIS_VOICE_HE,
JARVIS_VOICE_EN). The page asks one sentence at a time and plays each while the next is made, and falls back to
the browser's own voice if this fails. The text goes to Microsoft, as Edge's Read aloud does; it is not an
official API, so it may stop working one day (JARVIS_TTS=0 turns it off).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Final

HEBREW_RE: Final = re.compile(r"[֐-׿]")
DEFAULT_EN: Final = "en-US-AndrewNeural"
DEFAULT_HE: Final = "he-IL-AvriNeural"
MAX_CHARS: Final = 1500

Speaker = Callable[[str], bytes]  # text -> MP3


def voice_for(text: str, english: str = DEFAULT_EN, hebrew: str = DEFAULT_HE) -> str:
    return hebrew if HEBREW_RE.search(text) else english


async def _synthesize(text: str, voice: str) -> bytes:
    import edge_tts

    audio = bytearray()
    async for chunk in edge_tts.Communicate(text, voice).stream():
        if chunk.get("type") == "audio" and isinstance(chunk.get("data"), bytes):
            audio += chunk["data"]
    return bytes(audio)


def edge_speaker(english: str = DEFAULT_EN, hebrew: str = DEFAULT_HE) -> Speaker:
    """A speaker for the Brain's worker threads (each call runs its own event loop)."""

    def speak(text: str) -> bytes:
        audio = asyncio.run(_synthesize(text[:MAX_CHARS], voice_for(text, english, hebrew)))
        if not audio:
            raise RuntimeError("no audio came back")
        return audio

    return speak
