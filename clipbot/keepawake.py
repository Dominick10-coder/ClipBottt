"""Keep Windows from sleeping while ClipBot is working (like a video player does).

Uses SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED), Windows' official "this app needs the
system awake" request. It blocks *idle* sleep only: closing the lid or pressing the power button still
follows Windows' own settings. Mode (config power.keep_awake):
  plugged_in (default) - stay awake only while on charger power
  always               - stay awake on battery too
  never                - let Windows decide
"""
from __future__ import annotations

import ctypes
import logging
import sys
import threading

log = logging.getLogger(__name__)
ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001


class _PowerStatus(ctypes.Structure):
    _fields_ = [("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte), ("BatteryLifePercent", ctypes.c_byte),
                ("SystemStatusFlag", ctypes.c_byte), ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]


def on_charger() -> bool:
    if sys.platform != "win32":
        return True
    st = _PowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
        return True
    return st.ACLineStatus == 1


def should_stay_awake(mode: str, plugged: bool) -> bool:
    return mode == "always" or (mode == "plugged_in" and plugged)


class KeepAwake(threading.Thread):
    def __init__(self, mode: str = "plugged_in"):
        super().__init__(daemon=True, name="keep-awake")
        self.mode, self._halt, self.active = mode, threading.Event(), False

    def stop(self) -> None:
        self._halt.set()

    def run(self) -> None:
        if sys.platform != "win32" or self.mode == "never":
            return
        k32 = ctypes.windll.kernel32
        while not self._halt.is_set():
            want = should_stay_awake(self.mode, on_charger())
            if want != self.active:
                k32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if want else 0))
                self.active = want
                log.info("Keep awake: %s", "on (plugged in)" if want else "off (on battery)")
            self._halt.wait(60)
        k32.SetThreadExecutionState(ES_CONTINUOUS)
