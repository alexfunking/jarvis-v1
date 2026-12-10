"""Hands-free voice (ears.py): the wake word, the sentence after it, muting, the follow-up window and the routes.
No microphone and no model: frames, the wake scorer and the transcriber are injected."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator
from pathlib import Path

import numpy as np
from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent

from jarvis.brain import ears as ears_mod
from jarvis.brain import status
from jarvis.brain.app import create_app
from jarvis.brain.conversations import ConversationStore
from jarvis.brain.ears import FRAME, Ears, Endpointer
from jarvis.brain.tasks import TaskQueue

AUTH = {"Authorization": f"Bearer {TOKEN}"}
rng = np.random.default_rng(7)


def quiet(n: int) -> list[object]:
    return [rng.normal(0, 40, FRAME).astype(np.int16) for _ in range(n)]


def speech(n: int) -> list[object]:
    return [rng.normal(0, 7000, FRAME).astype(np.int16) for _ in range(n)]


WAKE = np.full(FRAME, 7, dtype=np.int16)  # the fake scorer's "Hey Jarvis"


class FakeMic:
    def __init__(self, frames: list[object]) -> None:
        self.frames_ = frames

    def frames(self, stop: threading.Event) -> Iterator[object]:
        for frame in self.frames_:
            if stop.is_set():
                return
            yield frame


def scorer_factory() -> ears_mod.WakeScorer:
    def score(frame: object) -> float:
        return 1.0 if int(np.asarray(frame)[0]) == 7 and int(np.asarray(frame)[-1]) == 7 else 0.0
    return score


def make(tmp_path: Path, frames: list[object], said: str = "what is on my calendar") -> tuple[Ears, list[bytes]]:
    clips: list[bytes] = []

    def transcriber(path: Path) -> str:
        clips.append(path.read_bytes())
        return said

    ears = Ears(tmp_path, transcriber, mic=FakeMic(frames), scorer_factory=scorer_factory)
    ears.set_on(True)
    ears.poll(-1)  # a window is open
    return ears, clips


def events_after(ears: Ears, wait_for: str = "", timeout: float = 3.0) -> list[dict[str, object]]:
    deadline = time.time() + timeout
    while time.time() < deadline:
        got = ears.poll(0)["events"]
        assert isinstance(got, list)
        if not wait_for or any(e["type"] == wait_for for e in got):
            return got
        time.sleep(0.02)
    return ears.poll(0)["events"]  # type: ignore[return-value]


def test_hey_jarvis_then_a_sentence_is_heard_and_the_clip_deleted(tmp_path: Path) -> None:
    ears, clips = make(tmp_path, quiet(10) + [WAKE] + speech(12) + quiet(30) + quiet(5))
    ears._session()
    events = events_after(ears, "heard")
    assert [e["type"] for e in events] == ["wake", "stopped", "heard"]
    assert events[0]["follow"] is False and events[2]["text"] == "what is on my calendar"
    assert clips and clips[0][:4] == b"RIFF"
    assert not list((tmp_path / "voice").iterdir())  # the WAV went right after transcribing


def test_without_the_wake_word_nothing_is_recorded(tmp_path: Path) -> None:
    ears, clips = make(tmp_path, quiet(10) + speech(20) + quiet(30))
    ears._session()
    assert events_after(ears) == [] and clips == []


def test_a_wake_with_nothing_said_is_cancelled(tmp_path: Path) -> None:
    ears, clips = make(tmp_path, [WAKE] + quiet(int(ears_mod.NOTHING_SAID_SECONDS / ears_mod.FRAME_SECONDS) + 5))
    ears._session()
    assert [e["type"] for e in events_after(ears, "nothing")] == ["wake", "nothing"] and clips == []


def test_muted_while_jarvis_speaks_and_a_follow_up_needs_no_wake_word(tmp_path: Path) -> None:
    ears, clips = make(tmp_path, [WAKE] + speech(10) + quiet(30))
    ears.mute(True)
    ears._session()
    assert events_after(ears) == [] and clips == []  # his own "Hey Jarvis" did not wake him

    ears, clips = make(tmp_path, quiet(3) + speech(10) + quiet(30))
    ears.mute(False)
    ears.follow()
    ears._session()
    events = events_after(ears, "heard")
    assert [e["type"] for e in events] == ["wake", "stopped", "heard"] and events[0]["follow"] is True


def test_a_heard_sentence_goes_to_one_window_only(tmp_path: Path) -> None:
    ears, _ = make(tmp_path, [WAKE] + speech(10) + quiet(30))
    ears._session()
    first = events_after(ears, "heard")
    second = ears.poll(0)["events"]
    assert any(e["type"] == "heard" for e in first)
    assert isinstance(second, list) and [e["type"] for e in second] == ["wake", "stopped"]
    assert ears.poll(-1)["events"] == []  # a new window only learns the sequence number


def test_the_long_poll_returns_when_something_is_heard(tmp_path: Path) -> None:
    ears, _ = make(tmp_path, [])
    seq = int(str(ears.poll(-1)["seq"]))
    threading.Timer(0.2, lambda: ears._emit("wake", follow=False)).start()
    started = time.time()
    got = ears.poll(seq, wait=3)
    assert time.time() - started < 2 and [e["type"] for e in got["events"]] == ["wake"]  # type: ignore[attr-defined]


def test_the_microphone_closes_when_no_window_asks(tmp_path: Path) -> None:
    now = [1000.0]
    ears = Ears(tmp_path, None, mic=FakeMic([]), scorer_factory=scorer_factory, clock=lambda: now[0])
    assert not ears._wanted()  # off
    ears.set_on(True)
    ears.poll(-1)
    assert ears._wanted()
    now[0] += ears_mod.OPEN_SECONDS + 1
    assert not ears._wanted()
    ears.set_on(False)
    assert Ears(tmp_path, None).on is False


def test_the_endpointer_stops_after_speech_and_quiet() -> None:
    end = Endpointer()
    verdicts = [end.feed(0.2, 0.08) for _ in range(10)] + [end.feed(0.001, 0.08) for _ in range(30)]
    assert "stop" in verdicts and "cancel" not in verdicts
    idle = Endpointer(nothing=1.0)
    assert [idle.feed(0.001, 0.08) for _ in range(20)][-1] == "cancel"


def test_resample_gives_one_frame() -> None:
    out = ears_mod.resample(np.arange(3528, dtype=np.int16), 44100)
    assert len(np.asarray(out)) == FRAME


def test_the_routes_need_the_token_and_keep_the_setting(tmp_path: Path) -> None:
    queue = TaskQueue(EchoAgent(), ConversationStore())
    ears = Ears(tmp_path, None, mic=FakeMic([]), scorer_factory=scorer_factory)
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   queue, ears=ears))
    assert client.get("/api/ears/events").status_code == 401
    assert client.post("/api/ears", json={"on": True}).status_code == 401
    assert client.get("/api/ears/events", headers=AUTH).json()["on"] is False
    assert client.post("/api/ears", json={"on": True}, headers=AUTH).json()["on"] is True
    assert Ears(tmp_path, None).on is True  # kept in data/ears.json
    client.post("/api/ears", json={"muted": True}, headers=AUTH)
    assert ears._muted_until > time.time()
    client.post("/api/ears", json={"muted": False, "follow": True}, headers=AUTH)
    assert ears._muted_until == 0 and ears._follow_until > time.time()
    assert client.get("/api/ears/events?since=0&wait=99", headers=AUTH).status_code == 422
    off = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False, queue))
    assert off.get("/api/ears/events", headers=AUTH).json()["available"] is False
    assert off.post("/api/ears", json={"on": True}, headers=AUTH).status_code == 503


def test_the_endpointer_stops_when_room_noise_stays_above_a_sunken_floor() -> None:
    end = Endpointer()
    feed = [0.002] * 6 + [0.03] * 15 + [0.010] * 80  # the floor dipped to 0.002; the room sits at 0.010 afterwards
    assert "stop" in [end.feed(rms, 0.08) for rms in feed]
