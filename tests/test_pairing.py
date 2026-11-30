"""Pairing a phone with a one-time code."""

from __future__ import annotations

from fastapi.testclient import TestClient
from test_brain import TOKEN, EchoAgent

from jarvis.brain import pairing, status
from jarvis.brain.app import create_app
from jarvis.brain.conversations import ConversationStore
from jarvis.brain.tasks import TaskQueue

AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_a_code_works_once_and_expires() -> None:
    now = [1000.0]
    codes = pairing.PairCodes("tok", clock=lambda: now[0])
    code, seconds = codes.new_code()
    assert len(code) == 6 and code.isdigit() and seconds == pairing.CODE_SECONDS
    assert codes.claim(code) == "tok" and codes.claim(code) is None
    late, _ = codes.new_code()
    now[0] += pairing.CODE_SECONDS + 1
    assert codes.claim(late) is None


def test_wrong_codes_lock_claims_for_a_while() -> None:
    now = [1000.0]
    codes = pairing.PairCodes("tok", clock=lambda: now[0])
    good, _ = codes.new_code()
    for _ in range(pairing.MAX_FAILURES):
        assert codes.claim("000000" if good != "000000" else "111111") is None
    assert codes.locked() and codes.claim(good) is None  # even the right code waits
    now[0] += pairing.LOCK_SECONDS + 1
    fresh, _ = codes.new_code()
    assert not codes.locked() and codes.claim(fresh) == "tok"


def test_the_pairing_api() -> None:
    client = TestClient(create_app(TOKEN, lambda: status.Status([], None, None), lambda: [], lambda k, n: False,
                                   TaskQueue(EchoAgent(), ConversationStore())))
    assert client.post("/api/pair").status_code == 401  # making a code needs the token
    code = client.post("/api/pair", headers=AUTH).json()["code"]
    assert client.post("/api/pair/claim", json={"code": "12ab56"}).status_code == 422
    assert client.post("/api/pair/claim", json={"code": code}).json() == {"token": TOKEN}
    assert client.post("/api/pair/claim", json={"code": code}).status_code == 403  # used up
