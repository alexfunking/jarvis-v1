"""Local speech to text (local_speech.py) with a fake model: no download, no network."""

from __future__ import annotations

import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from jarvis.brain import local_speech


def write_wav(path: Path, seconds: float, rate: int = 16000, channels: int = 1) -> Path:
    samples = np.zeros(int(seconds * rate) * channels, dtype=np.int16)
    with wave.open(str(path), "wb") as out:
        out.setnchannels(channels)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(samples.tobytes())
    return path


class FakeModel:
    def __init__(self, text: str) -> None:
        self.text = text
        self.calls = 0

    def transcribe(self, audio: np.ndarray, **_: object) -> tuple[list[object], object]:
        self.calls += 1
        return [SimpleNamespace(text=" " + self.text + " ")], None


class BrokenModel:
    def transcribe(self, audio: np.ndarray, **_: object) -> tuple[list[object], object]:
        raise OSError("no model on this computer")


def whisper_with(model: object) -> local_speech.LocalWhisper:
    whisper = local_speech.LocalWhisper("base")
    whisper._model = model  # the loaded model, injected instead of downloaded
    return whisper


def test_a_wav_is_read_as_16k_float_and_resampled(tmp_path: Path) -> None:
    audio = local_speech.read_wav(write_wav(tmp_path / "a.wav", 1.0, rate=8000))
    assert audio.dtype == np.float32 and abs(len(audio) - 16000) <= 1


def test_stereo_is_mixed_down(tmp_path: Path) -> None:
    assert len(local_speech.read_wav(write_wav(tmp_path / "s.wav", 0.5, channels=2))) == 8000


def test_a_short_clip_is_nothing_and_the_model_is_not_called(tmp_path: Path) -> None:
    fake = FakeModel("hi")
    assert whisper_with(fake).transcribe(write_wav(tmp_path / "short.wav", 0.05)) is None
    assert fake.calls == 0


def test_the_sentence_comes_back_stripped(tmp_path: Path) -> None:
    text = whisper_with(FakeModel("What is on my calendar tomorrow")).transcribe(write_wav(tmp_path / "a.wav", 2.0))
    assert text == "What is on my calendar tomorrow"


def test_a_failing_local_model_uses_the_fallback(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    transcribe = local_speech.local_transcriber(
        fallback=lambda path: "from gemini", whisper=whisper_with(BrokenModel()))
    assert transcribe(write_wav(tmp_path / "a.wav", 2.0)) == "from gemini"
    assert "local model failed" in capsys.readouterr().err


def test_without_a_fallback_the_error_is_raised(tmp_path: Path) -> None:
    transcribe = local_speech.local_transcriber(whisper=whisper_with(BrokenModel()))
    with pytest.raises(OSError):
        transcribe(write_wav(tmp_path / "a.wav", 2.0))


def test_a_working_model_is_used_without_the_fallback(tmp_path: Path) -> None:
    transcribe = local_speech.local_transcriber(
        fallback=lambda path: pytest.fail("fallback must not run"), whisper=whisper_with(FakeModel("hello")))
    assert transcribe(write_wav(tmp_path / "a.wav", 2.0)) == "hello"
