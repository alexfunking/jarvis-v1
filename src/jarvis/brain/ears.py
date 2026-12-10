"""Hands-free voice: Jarvis listens for "Hey Jarvis" and takes the sentence after it.

The Brain opens the microphone only while a Jarvis window is open and asking (`/api/ears/events` polled in the
last OPEN_SECONDS), and only when the ears are on (`data/ears.json`, the HUD's EARS button and the tray). Audio stays
in memory: openWakeWord's bundled "hey_jarvis" model scores each 80 ms frame on this computer, and nothing is kept
or sent until it fires. Then the sentence is recorded until the speaker stops (`Endpointer`, the same rules as the
HUD's microphone), written to a WAV, transcribed (Gemini today), deleted, and handed to the page as a `heard`
event; the page asks it as a spoken request and reads the answer aloud. While the page speaks it mutes the ears
(no waking on its own voice), and afterwards it opens a short FOLLOW_SECONDS window in which a new question needs
no wake word.
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
import uuid
import wave
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Protocol

RATE: Final = 16000
FRAME: Final = 1280  # 80 ms, what openWakeWord scores
FRAME_SECONDS: Final = FRAME / RATE
WAKE_THRESHOLD: Final = 0.5
SILENCE_SECONDS: Final = 1.3
NOTHING_SAID_SECONDS: Final = 6.0
MAX_SECONDS: Final = 30.0
FOLLOW_SECONDS: Final = 6.0
OPEN_SECONDS: Final = 10.0  # no window polled for this long: the microphone closes
MUTE_SECONDS: Final = 90.0  # a page that muted the ears and then vanished (or lost the unmute) keeps them deaf no longer
KEEP_EVENTS: Final = 20

Transcriber = Callable[[Path], "str | None"]
WakeScorer = Callable[["object"], float]  # an int16 frame (numpy) -> 0..1


class Endpointer:
    """When a spoken sentence is over (see the HUD's makeEndpointer): speech is a level well above the quietest
    moments, and once spoken, quiet is far below that sentence's own peak, so a gain-lifted background still
    counts as quiet. `feed` returns "stop", "cancel" (nothing said) or None."""

    def __init__(self, silence: float = SILENCE_SECONDS, nothing: float = NOTHING_SAID_SECONDS) -> None:
        self.silence, self.nothing = silence, nothing
        self.floor: float | None = None
        self.peak = self.level = self.high = self.quiet = self.low = self.elapsed = 0.0
        self.spoke = False

    def feed(self, rms: float, seconds: float) -> str | None:
        self.elapsed += seconds
        self.level = self.level * 0.6 + rms * 0.4 if self.level else rms
        if self.floor is None or self.level < self.floor:
            self.floor = self.level
        else:
            self.floor += (self.level - self.floor) * 0.02
        self.peak = max(self.peak, self.level)
        if self.level > self.peak * 0.5:
            self.high += seconds
        if not self.spoke and self.high >= 0.3 and self.peak > max(self.floor * 4, self.floor + 0.01):
            self.spoke, self.quiet = True, 0.0
        if self.spoke:
            self.quiet = self.quiet + seconds if self.level < self.floor + (self.peak - self.floor) * 0.25 else 0.0
            # a floor that sank during a lull can leave steady room noise above that line for ever: a long stretch well
            # under the sentence's peak ends it too
            self.low = self.low + seconds if self.level < self.peak * 0.4 else 0.0
            if self.quiet >= self.silence or self.low >= self.silence * 2:
                return "stop"
        elif self.elapsed >= self.nothing:
            return "cancel"
        return None


class Microphone(Protocol):
    def frames(self, stop: threading.Event) -> Iterator["object"]: ...


class SoundDeviceMic:
    """The default input device at 16 kHz mono int16, in 80 ms frames, until `stop` is set."""

    def frames(self, stop: threading.Event) -> Iterator[object]:
        import numpy as np
        import sounddevice as sd

        chunks: queue.Queue[object] = queue.Queue(maxsize=200)

        def callback(data: object, _frames: int, _time: object, _status: object) -> None:
            try:
                chunks.put_nowait(np.copy(data).reshape(-1))  # type: ignore[call-overload]
            except queue.Full:
                pass

        try:
            stream = sd.InputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME, callback=callback)
            native = RATE
        except Exception:  # noqa: BLE001 - a device that will not open at 16 kHz: take its own rate and resample
            native = int(sd.query_devices(kind="input")["default_samplerate"])
            stream = sd.InputStream(samplerate=native, channels=1, dtype="int16",
                                    blocksize=round(FRAME * native / RATE), callback=callback)
        with stream:
            while not stop.is_set():
                try:
                    chunk = chunks.get(timeout=0.5)
                except queue.Empty:
                    continue
                yield chunk if native == RATE else resample(chunk, native)


def resample(chunk: object, rate: int) -> object:
    """One frame from `rate` to RATE, by linear interpolation (enough for a wake word and for speech to text)."""
    import numpy as np

    data = np.asarray(chunk, dtype=np.float32)
    positions = np.linspace(0, len(data) - 1, FRAME)
    return np.interp(positions, np.arange(len(data)), data).astype(np.int16)


def hey_jarvis_scorer() -> WakeScorer:
    """openWakeWord's bundled "hey_jarvis" model on the CPU."""
    import os
    import warnings

    import openwakeword
    from openwakeword.model import Model

    path = os.path.join(os.path.dirname(openwakeword.__file__), "resources", "models", "hey_jarvis_v0.1.onnx")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # "CUDA is not available": the CPU is what it is meant for
        model = Model(wakeword_model_paths=[path])

    def score(frame: object) -> float:
        return float(max(model.predict(frame).values()))

    score.reset = model.reset  # type: ignore[attr-defined]
    return score


def rms_of(frame: object) -> float:
    import numpy as np

    data = np.asarray(frame, dtype=np.float32) / 32768.0
    return float(np.sqrt(np.mean(data * data))) if data.size else 0.0


@dataclass
class Ears:
    data_dir: Path
    transcriber: Transcriber | None
    mic: Microphone = field(default_factory=SoundDeviceMic)
    scorer_factory: Callable[[], WakeScorer] = hey_jarvis_scorer
    clock: Callable[[], float] = time.time
    state: str = "off"  # off, sleeping (no window), waiting (for "Hey Jarvis"), listening, transcribing, muted
    _events: deque[dict[str, object]] = field(default_factory=lambda: deque(maxlen=KEEP_EVENTS))
    _lock: threading.Condition = field(default_factory=threading.Condition)
    _last_poll: float = 0.0
    _muted_until: float = 0.0
    _busy: bool = False
    _follow_until: float = 0.0
    _seq: int = 0

    # ---- what the page and the tray call -----------------------------------------------------------------------
    @property
    def settings_path(self) -> Path:
        return self.data_dir / "ears.json"

    @property
    def on(self) -> bool:
        try:
            return bool(json.loads(self.settings_path.read_text(encoding="utf-8")).get("on"))
        except (OSError, ValueError, AttributeError):
            return False

    def set_on(self, on: bool) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(json.dumps({"on": on}), encoding="utf-8")

    def poll(self, since: int, wait: float = 0.0) -> dict[str, object]:
        """An open window asks again as soon as it has an answer (a long poll, so a hidden window's slowed timers
        do not matter): this keeps the microphone open and hands it the events after `since`, waiting up to `wait`
        seconds for one. A `heard` sentence goes to one window only, so two open windows do not both ask it.
        `since` below 0 just answers the current sequence number."""
        with self._lock:
            self._last_poll = self.clock()
            if since >= 0 and wait > 0 and self._seq <= since:
                self._lock.wait(timeout=min(wait, OPEN_SECONDS / 2))
                self._last_poll = self.clock()
            events: list[dict[str, object]] = []
            if since >= 0:
                for event in self._events:
                    if int(str(event["seq"])) <= since or event.get("taken"):
                        continue
                    if event["type"] == "heard":
                        event["taken"] = True
                    events.append({k: v for k, v in event.items() if k != "taken"})
            return {"on": self.on, "state": self.state, "events": events, "seq": self._seq}

    def mute(self, muted: bool) -> None:
        with self._lock:
            self._muted_until = self.clock() + MUTE_SECONDS if muted else 0.0

    def follow(self) -> None:
        """After an answer was read aloud: a new question needs no wake word for FOLLOW_SECONDS."""
        with self._lock:
            self._follow_until = self.clock() + FOLLOW_SECONDS

    def _emit(self, kind: str, **values: object) -> None:
        with self._lock:
            self._seq += 1
            self._events.append({"seq": self._seq, "type": kind, "at": self.clock(), **values})
            self._lock.notify_all()

    def _wanted(self) -> bool:
        with self._lock:
            return self.on and self.clock() - self._last_poll < OPEN_SECONDS

    # ---- the listening loop ---------------------------------------------------------------------------------
    def run_forever(self) -> None:
        while True:
            if not self._wanted():
                self.state = "off" if not self.on else "sleeping"
                time.sleep(1.0)
                continue
            try:
                self._session()
            except Exception as exc:  # noqa: BLE001 - no microphone, a device change: try again soon
                print(f"ears: {type(exc).__name__}: {exc}", file=sys.stderr)
                self.state = "off"
                time.sleep(5.0)

    def _session(self) -> None:
        """One open microphone, until nobody is polling or the ears are turned off."""
        scorer = self.scorer_factory()
        stop = threading.Event()
        recording: list[object] | None = None
        endpoint: Endpointer | None = None
        last_check = 0.0
        self.state = "waiting"
        for frame in self.mic.frames(stop):
            now = self.clock()
            if now - last_check > 1.0:
                last_check = now
                if not self._wanted():
                    stop.set()
                    break
            with self._lock:
                muted, follow, busy = self._muted_until > now, self._follow_until > now, self._busy
            if busy:
                continue  # transcribing the last sentence
            if recording is None:
                if muted:
                    self.state = "muted"
                    continue
                self.state = "waiting"
                score = scorer(frame)
                woke = score >= WAKE_THRESHOLD
                if woke or follow:
                    if follow:
                        with self._lock:
                            self._follow_until = 0.0
                    wait = FOLLOW_SECONDS if follow and not woke else NOTHING_SAID_SECONDS
                    recording, endpoint = [], Endpointer(nothing=wait)
                    self.state = "listening"
                    self._emit("wake", follow=bool(follow and not woke))
                    print(f"ears: wake (follow={bool(follow and not woke)}, score={score:.2f})", file=sys.stderr)
                continue
            assert endpoint is not None
            recording.append(frame)
            verdict = endpoint.feed(rms_of(frame), FRAME_SECONDS)
            if verdict is None and len(recording) * FRAME_SECONDS < MAX_SECONDS:
                continue
            seen = (endpoint.floor, endpoint.peak, endpoint.spoke, endpoint.elapsed)
            clip, recording, endpoint = recording, None, None
            reset = getattr(scorer, "reset", None)
            if callable(reset):
                reset()  # the sentence after the wake word must not wake it again
            if verdict == "cancel":
                print(f"ears: cancel (floor={seen[0]}, peak={seen[1]:.4f}, spoke={seen[2]}, after {seen[3]:.1f}s)", file=sys.stderr)
                self._emit("nothing")
                continue
            if self.transcriber is None:
                self._emit("error", message="speech to text needs Gemini (agy) on this computer")
                continue
            self._emit("stopped")  # the page stops saying "listening": the sentence is over, now it is transcribed
            with self._lock:
                self._busy = True
            self.state = "transcribing"
            threading.Thread(target=self._hear, args=(clip,), daemon=True).start()

    def _hear(self, clip: list[object]) -> None:
        """Speech to text for one sentence, off the listening loop (which skips frames meanwhile)."""
        try:
            self._transcribe(clip)
        except Exception as exc:  # noqa: BLE001 - say so on the page and keep listening
            self._emit("error", message=f"could not transcribe ({type(exc).__name__})")
        finally:
            with self._lock:
                self._busy = False

    def _transcribe(self, clip: list[object]) -> None:
        import numpy as np

        assert self.transcriber is not None
        folder = self.data_dir / "voice"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"ears-{uuid.uuid4().hex[:10]}.wav"
        try:
            with wave.open(str(path), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(RATE)
                out.writeframes(np.concatenate([np.asarray(c, dtype=np.int16) for c in clip]).tobytes())
            text = (self.transcriber(path) or "").strip()
        finally:
            path.unlink(missing_ok=True)
        if text:
            self._emit("heard", text=text)
        else:
            print("ears: transcript was empty", file=sys.stderr)
            self._emit("nothing")
