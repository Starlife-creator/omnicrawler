"""User-priority yielding policy; reads only system load/idle, never window content."""
from __future__ import annotations

import os
import time
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class PrioritySignals:
    foreground_active: bool | None
    cpu_percent: float | None = None
    memory_percent: float | None = None
    gpu_percent: float | None = None
    sampled_at: float = 0.0


@dataclass(frozen=True, slots=True)
class PriorityDecision:
    limit: int
    reason: str
    expires_at: float
    confidence: str
    mode: str
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _pct(value: Any) -> float | None:
    if type(value) in (int, float) and 0 <= value <= 100:
        return float(value)
    return None


def _high(value: Any) -> bool:
    percentage = _pct(value)
    return percentage is not None and percentage >= 90.0


class UserPriorityPolicy:
    def __init__(self, maximum: int, *, minimum: int = 1, mode: str = "auto",
                 recovery_seconds: float = 15.0, sample_seconds: float = 1.0) -> None:
        self.maximum = max(1, int(maximum))
        self.minimum = max(1, min(self.maximum, int(minimum)))
        self.mode = mode if mode in {"auto", "fixed", "pause"} else "auto"
        self.recovery_seconds = max(0.0, float(recovery_seconds))
        self.sample_seconds = max(0.0, float(sample_seconds))
        self.limit = self.minimum if self.mode == "pause" else self.maximum
        self._pressure_streak = 0
        self._low_since: float | None = None
        self._pause_until: float | None = None

    def pause_heavy(self, seconds: float, *, now: float) -> None:
        self._pause_until = float(now) + max(0.0, float(seconds))
        self.limit = self.minimum

    def observe(self, signals: PrioritySignals) -> PriorityDecision:
        now = float(signals.sampled_at)
        if self.mode == "fixed":
            return PriorityDecision(self.maximum, "维持所选档位", now + self.recovery_seconds,
                                    "measured", "fixed")
        if self.mode == "pause" or (self._pause_until is not None and now < self._pause_until):
            until = self._pause_until if self._pause_until is not None else now + self.sample_seconds
            return PriorityDecision(self.minimum, "暂停重负载", until, "measured", "pause")
        high = _high(signals.cpu_percent) or _high(signals.memory_percent) or _high(signals.gpu_percent)
        if signals.foreground_active is True:
            high = True
        if signals.foreground_active is None:
            self._pressure_streak = 0
            self._low_since = None
            return PriorityDecision(min(2, self.maximum), "缺少前台交互信号，保守档",
                                    now + self.sample_seconds, "insufficient", "auto")
        if high:
            self._low_since = None
            self._pressure_streak += 1
            if self._pressure_streak == 1:
                self.limit = min(self.limit, min(2, self.maximum))
            else:
                self.limit = max(self.minimum, self.limit - 1)
                self._pressure_streak = 0
            return PriorityDecision(self.limit, "前台或系统压力，降低新重任务配额",
                                    now + self.sample_seconds, "measured", "auto")
        self._pressure_streak = 0
        if self._low_since is None:
            self._low_since = now
        elif now - self._low_since >= self.recovery_seconds and self.limit < self.maximum:
            self.limit = min(self.maximum, self.limit + 1)
            self._low_since = now
        confidence = ("measured" if signals.cpu_percent is not None and signals.memory_percent is not None
                      and signals.gpu_percent is not None else "partial")
        return PriorityDecision(self.limit, "低压稳定，逐步恢复", now + self.recovery_seconds,
                                confidence, "auto")


def local_user_priority_signals(*, now: float | None = None) -> PrioritySignals:
    """Read only idle time and aggregate load percentages; no titles, keys or mouse content."""
    cpu = memory = gpu = None
    try:
        import psutil
        cpu = _pct(psutil.cpu_percent(interval=None))
        memory = _pct(psutil.virtual_memory().percent)
    except (ImportError, OSError, AttributeError):
        pass
    active = None
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            class _LastInput(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
            info = _LastInput()
            info.cbSize = ctypes.sizeof(info)
            windll = getattr(ctypes, "windll", None)
            if windll is not None and windll.user32.GetLastInputInfo(ctypes.byref(info)):
                tick = int(windll.kernel32.GetTickCount64()) & 0xFFFFFFFF
                idle = ((tick - int(info.dwTime)) & 0xFFFFFFFF) / 1000.0
                active = idle < 2.0
        except (OSError, AttributeError, TypeError, ValueError):
            active = None
    return PrioritySignals(active, cpu, memory, gpu, time.monotonic() if now is None else now)
