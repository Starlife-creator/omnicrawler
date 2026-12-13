"""Cancellation checks for the live ordinary run, not a later explicit export."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from ..runtime.run_control import RunControl
from ..state import StateStore


class DeliveryStoppedError(RuntimeError):
    """The caller stopped this delivery before its success receipt."""

    def __init__(self, cutoff: DeliveryCutoff):
        super().__init__("交付确认前已取消")
        self.cutoff = cutoff


_current: ContextVar[DeliveryCutoff | None] = ContextVar("delivery_cutoff", default=None)


@dataclass
class DeliveryCutoff:
    state: StateStore
    run_id: str
    control: RunControl
    generation: str
    should_stop: Callable[[], bool] | None
    _active: bool = field(default=False, init=False)

    @contextmanager
    def active(self) -> Iterator[None]:
        token = _current.set(self)
        self._active = True
        try:
            yield
        finally:
            self._active = False  # A copied callback context must expire, too.
            _current.reset(token)

    @staticmethod
    def for_run(state: StateStore, run_id: str | None) -> DeliveryCutoff | None:
        current = _current.get()
        return current if current and current._active and current.state is state and current.run_id == run_id else None

    def stopped(self, *, poll: bool = True) -> bool:
        # A late predicate belongs to this invocation only. Never send a
        # stop command to the current workspace on behalf of an older run.
        current = self.control.read()
        if not current.get("generation") or type(current.get("stop_requested")) is not bool:
            raise RuntimeError("无法确认任务控制状态，未提交交付")
        if current["generation"] != self.generation or current["stop_requested"]:
            return True
        if poll and self.should_stop is not None:
            return self.should_stop() or self.stopped(poll=False)
        return False

    def check(self, *, poll: bool = False) -> None:
        if self.stopped(poll=poll):
            raise DeliveryStoppedError(self)
