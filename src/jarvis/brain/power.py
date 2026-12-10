"""Keep the computer awake while Jarvis is working, and only then.

A request can take minutes (research, a team of subagents, a change waiting for the user), and Windows sleeps the
computer on its idle timer, which cut the work off when the screen went dark. While a request is queued or running, or
an approval or question waits for the user, the Brain holds a Windows power request: the system and its execution are
"required", the display is not, so the screen turns off normally and the computer keeps running. The request is
released `RELEASE_AFTER_SECONDS` after the last work ends. No power or sleep setting is ever changed: the request
belongs to this process and disappears with it, so a crash cannot leave the computer unable to sleep.

It does not stop a sleep the user asks for (the lid, the power button, Start, Sleep) or a critically low battery.
"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final, Protocol

CHECK_SECONDS: Final = 10.0
RELEASE_AFTER_SECONDS: Final = 90.0
REASON: Final = "Jarvis is working on a request"


class Awake(Protocol):
    def hold(self) -> None: ...

    def release(self) -> None: ...


class WindowsAwake:
    """`PowerCreateRequest` with the system and execution requests (not the display one)."""

    SYSTEM_REQUIRED: Final = 1
    EXECUTION_REQUIRED: Final = 3

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        class Detailed(ctypes.Structure):
            _fields_ = [("LocalizedReasonModule", wintypes.HMODULE), ("LocalizedReasonId", wintypes.ULONG),
                        ("ReasonStringCount", wintypes.ULONG), ("ReasonStrings", ctypes.POINTER(ctypes.c_wchar_p))]

        class Union(ctypes.Union):
            _fields_ = [("Detailed", Detailed), ("SimpleReasonString", ctypes.c_wchar_p)]

        class Context(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("Flags", wintypes.DWORD), ("Reason", Union)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined, unused-ignore]
        kernel.PowerCreateRequest.restype = wintypes.HANDLE
        kernel.PowerCreateRequest.argtypes = [ctypes.POINTER(Context)]
        for name in ("PowerSetRequest", "PowerClearRequest"):
            function = getattr(kernel, name)
            function.restype = wintypes.BOOL
            function.argtypes = [wintypes.HANDLE, ctypes.c_int]
        context = Context(0, 1)  # version 0, POWER_REQUEST_CONTEXT_SIMPLE_STRING
        context.Reason.SimpleReasonString = REASON
        self._kernel = kernel
        self._ctypes = ctypes
        self._handle = kernel.PowerCreateRequest(ctypes.byref(context))
        self._held = False
        if not self._handle or self._handle == wintypes.HANDLE(-1).value:
            raise OSError("PowerCreateRequest failed")

    def hold(self) -> None:
        if not self._held:
            for kind in (self.SYSTEM_REQUIRED, self.EXECUTION_REQUIRED):
                if not self._kernel.PowerSetRequest(self._handle, kind):  # a refused call must not pass as held
                    raise OSError(self._ctypes.get_last_error(), "PowerSetRequest was refused")
            self._held = True

    def release(self) -> None:
        if self._held:
            for kind in (self.SYSTEM_REQUIRED, self.EXECUTION_REQUIRED):
                self._kernel.PowerClearRequest(self._handle, kind)
            self._held = False


class NoAwake:
    """Where there is no power request (not Windows): nothing to hold."""

    def hold(self) -> None:
        pass

    def release(self) -> None:
        pass


def default_awake() -> Awake:
    if sys.platform != "win32":
        return NoAwake()
    try:
        return WindowsAwake()
    except (OSError, AttributeError):
        return NoAwake()


@dataclass
class AwakeWhileBusy:
    """Holds the request while `busy()` is true and for a short while after, then releases it."""

    busy: Callable[[], bool]
    awake: Awake
    clock: Callable[[], float] = time.time
    release_after: float = RELEASE_AFTER_SECONDS
    holding: bool = False
    _last_busy: float = field(default=0.0, repr=False)

    def check(self) -> bool:
        """One look: take the request when there is work, give it back once it has been quiet long enough."""
        now = self.clock()
        if self.busy():
            self._last_busy = now
            if not self.holding:
                self.awake.hold()
                self.holding = True
        elif self.holding and now - self._last_busy >= self.release_after:
            self.awake.release()
            self.holding = False
        return self.holding

    def state(self) -> str:
        return "holding: a request is running" if self.holding else "idle"

    def forever(self, every: float = CHECK_SECONDS) -> None:
        stop = threading.Event()
        while not stop.wait(every):
            try:
                self.check()
            except Exception as exc:  # noqa: BLE001 - the thread must outlive one bad look
                print(f"keep-awake check failed: {type(exc).__name__}", file=sys.stderr)


def on_battery() -> bool:
    """True while this computer runs on its battery. A desktop, or any error, counts as plugged in."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class Status(ctypes.Structure):
            _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                        ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                        ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD)]

        status = Status()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):  # type: ignore[attr-defined, unused-ignore]
            return False
        return bool(status.ACLineStatus == 0)
    except (OSError, AttributeError):
        return False
