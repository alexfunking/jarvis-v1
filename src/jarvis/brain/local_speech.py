"""Speech to text on this computer: faster-whisper on the CPU (JARVIS_STT=local, the default).

The audio never leaves the computer. The model loads once, on the first clip (the first start downloads it into
the Hugging Face cache), and a lock keeps the hands-free listener and Telegram from loading it twice. A clip that
the local model cannot read at all falls back to Gemini when that is set up, so a missing model never silences
Jarvis. Measured on the laptop (AMD integrated graphics, so CPU only; int8): `base` about 0.7 s for a 4 s clip, `small` about 2 s.
"""

from __future__ import annotations

import sys
import threading
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Final

import numpy as np

RATE: Final = 16000
DEFAULT_MODEL: Final = "base"


def read_wav(path: Path) -> np.ndarray:
    """A mono WAV as float32 at 16 kHz, the way faster-whisper takes it (linear resampling when needed)."""
    with wave.open(str(path), "rb") as wav:
        channels, width, rate = wav.getnchannels(), wav.getsampwidth(), wav.getframerate()
        raw = wav.readframes(wav.getnframes())
    if width != 2:
        raise ValueError("expected 16-bit audio")
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    if rate != RATE and len(data) > 1:
        positions = np.linspace(0, len(data) - 1, int(len(data) * RATE / rate))
        data = np.interp(positions, np.arange(len(data)), data).astype(np.float32)
    return data


class LocalWhisper:
    """One faster-whisper model, loaded on first use and shared by every caller."""

    def __init__(self, model: str = DEFAULT_MODEL) -> None:
        self.model_name = model
        self._model: object | None = None
        self._lock = threading.Lock()

    def _load(self) -> object:
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel  # type: ignore[import-not-found, unused-ignore]

                self._model = WhisperModel(self.model_name, device="cpu", compute_type="int8")
            return self._model

    def transcribe(self, path: Path) -> str | None:
        model = self._load()
        audio = read_wav(path)
        if len(audio) < RATE // 10:  # under a tenth of a second is no sentence
            return None
        segments, _info = model.transcribe(audio, beam_size=1, vad_filter=True)  # type: ignore[attr-defined]
        text = " ".join(segment.text.strip() for segment in segments).strip()
        return text or None


def local_transcriber(model: str = DEFAULT_MODEL, fallback: Callable[[Path], str | None] | None = None,
                      whisper: LocalWhisper | None = None) -> Callable[[Path], str | None]:
    """The transcriber the ears and Telegram use: local Whisper, with `fallback` (Gemini) if it fails."""
    whisper = whisper or LocalWhisper(model)

    def transcribe(path: Path) -> str | None:
        try:
            return whisper.transcribe(path)
        except Exception as exc:  # noqa: BLE001 - a model that will not load must not silence Jarvis
            print(f"speech: local model failed ({type(exc).__name__}), using the fallback", file=sys.stderr)
            if fallback is None:
                raise
            return fallback(path)

    return transcribe
