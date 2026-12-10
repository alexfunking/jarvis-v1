"""Keep-awake while working (power.py): the request is taken when there is work, kept for a grace period after it, and
given back; the Windows backend is exercised for real but changes no setting and is released at once."""

from __future__ import annotations

import sys

import pytest

from jarvis.brain import power
from jarvis.brain.power import AwakeWhileBusy


class FakeAwake:
    def __init__(self) -> None:
        self.holds = 0
        self.releases = 0

    def hold(self) -> None:
        self.holds += 1

    def release(self) -> None:
        self.releases += 1


def make(busy: list[bool]) -> tuple[AwakeWhileBusy, FakeAwake, list[float]]:
    now = [1000.0]
    fake = FakeAwake()
    return AwakeWhileBusy(busy=lambda: busy[0], awake=fake, clock=lambda: now[0], release_after=90), fake, now


def test_work_takes_the_request_once_and_idle_alone_never_does() -> None:
    busy = [False]
    keeper, fake, now = make(busy)
    assert keeper.check() is False and fake.holds == 0
    busy[0] = True
    assert keeper.check() is True and keeper.check() is True
    assert fake.holds == 1  # taken once, not at every look
    assert keeper.state().startswith("holding")


def test_it_is_kept_through_the_grace_period_and_released_after() -> None:
    busy = [True]
    keeper, fake, now = make(busy)
    keeper.check()
    busy[0] = False
    now[0] += 60  # quiet, but inside the 90 seconds: the answer is still being sent
    assert keeper.check() is True and fake.releases == 0
    now[0] += 40  # 100 s after the last work
    assert keeper.check() is False and fake.releases == 1
    assert keeper.state() == "idle"
    keeper.check()
    assert fake.releases == 1  # not released twice


def test_new_work_inside_the_grace_period_keeps_one_request() -> None:
    busy = [True]
    keeper, fake, now = make(busy)
    keeper.check()
    busy[0] = False
    now[0] += 50
    keeper.check()
    busy[0] = True
    now[0] += 10
    keeper.check()
    busy[0] = False
    now[0] += 80  # 80 s after the newer work
    assert keeper.check() is True
    assert (fake.holds, fake.releases) == (1, 0)


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows power request")
def test_the_windows_request_can_be_taken_and_given_back() -> None:
    awake = power.WindowsAwake()
    awake.hold()
    awake.hold()  # a second hold is a no-op
    assert awake._held is True
    awake.release()
    assert awake._held is False
    awake.release()


def test_without_windows_nothing_is_held(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    backend = power.default_awake()
    backend.hold()
    backend.release()
    assert isinstance(backend, power.NoAwake)
