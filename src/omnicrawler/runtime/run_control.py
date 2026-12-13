from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..core.file_lock import file_lock
from ..core.utils import atomic_write, utcnow


class RunControl:
    """Small cross-process control file used by the CLI and GUI to pause/resume safely."""

    def __init__(self, workspace: Path) -> None:
        self.path = workspace / "run_control.json"
        self._lock = threading.RLock()

    def read(self) -> dict[str, Any]:
        with self._lock:
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {"paused": False, "stop_requested": False}
        return raw if isinstance(raw, dict) else {"paused": False, "stop_requested": False}

    def update(self, *, paused: bool | None = None, stop_requested: bool | None = None) -> dict[str, Any]:
        return self._transition(paused=paused, stop_requested=stop_requested)

    def _transition(self, *, paused: bool | None, stop_requested: bool | None,
                    new_generation: bool = False) -> dict[str, Any]:
        # All CLI/GUI/process writers must serialize the whole read-modify-write.
        # Lock a stable sibling: replacing the JSON invalidates a lock on the JSON itself.
        with self._lock, file_lock(self.path.with_suffix(".lock")):
            state = self.read()
            if new_generation:
                state = {"paused": False, "stop_requested": False, "generation": uuid4().hex}
            elif state.get("stop_requested"):
                return state  # Terminal for this generation; only an actual new run resets it.
            else:
                if paused is not None:
                    if paused and (not state.get("paused") or not state.get("pause_request_id")):
                        state["pause_request_id"] = uuid4().hex
                    state["paused"] = bool(paused)
                if stop_requested is not None:
                    state["stop_requested"] = bool(stop_requested)
                if state.get("stop_requested"):
                    state["paused"] = False
                if not state.get("paused"):
                    state.pop("pause_request_id", None)
            state["updated_at"] = utcnow()
            atomic_write(self.path, json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"))
            return state

    def reset(self) -> dict[str, Any]:
        return self._transition(paused=False, stop_requested=False, new_generation=True)

    def pause(self) -> dict[str, Any]:
        return self.update(paused=True)

    def resume(self) -> dict[str, Any]:
        return self.update(paused=False, stop_requested=False)

    def request_stop(self) -> dict[str, Any]:
        return self.update(stop_requested=True, paused=False)

    #: 轮询间隔的下限/上限（秒）。
    #:
    #: ★ 2026-11-29：这两个值此前是**硬编码的 0.05 / 1.0**，而
    #: ``config_defaults.tuning.run_control_poll_{min,max}_seconds`` 声明了同名的
    #: 两个键（``validate_config` 还在校验「min >= 0 且 min <= max」）——
    #: ``validate_config` 是它们**唯一的读者**，改配置不会有任何效果。
    #: 现在由 ``configure_poll_bounds()` 从配置写入（缺省仍是同一组值）。
    _poll_min: float = 0.05
    _poll_max: float = 1.0

    def configure_poll_bounds(self, minimum: float, maximum: float) -> None:
        """按配置设置轮询区间；非法值**保持当前值不变**。

        ★ 为什么是「保持」而不是「回退默认」：配置写错时，当前值要么是默认
        （首次调用），要么是上一次**合法**的配置。两种都比硬塞一个默认值更接近
        用户意图，也不会让「改错一个数」把已经调好的间隔重置掉。

        两条硬边界：
        - 负数下限裁到 0（``sleep(0)`` 是让出时间片，不是忙等）；
        - 上限不得小于下限（否则 ``min(max, x)`` 会把所有间隔压到上限）。
        """
        try:
            low = max(0.0, float(minimum))
            high = max(low, float(maximum))
        except (TypeError, ValueError):
            return
        self._poll_min = low
        self._poll_max = high


    def wait_if_paused(
        self,
        *,
        notify: Callable[[str, dict[str, Any]], None] | None = None,
        poll_seconds: float = 0.25,
    ) -> bool:
        announced: tuple[object, object] | None = None
        while True:
            state = self.read()
            if state.get("stop_requested"):
                return False
            if not state.get("paused"):
                if announced is not None and notify:
                    notify("resumed", state)
                return True
            # Resume and pause can both land between polls. A fresh request
            # needs its own acknowledgement even if we never observed running.
            request = (state.get("generation"), state.get("pause_request_id"))
            if notify and request != announced:
                notify("paused", state)
                announced = request
            time.sleep(max(self._poll_min, min(self._poll_max, poll_seconds)))
