"""Cancellation checks for the live ordinary run, not a later explicit export."""
from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.utils import json_text
from ..quality.artifact_integrity import verify_artifacts
from ..runtime.resources import ResourceLimitError
from ..runtime.run_control import RunControl, generation_stopped
from ..state import StateStore
from .export_receipts import export_receipts_match


@dataclass(frozen=True, slots=True)
class ConfirmedDelivery:
    """Bound to a live handoff; never reconstruct ownership from a file name."""

    digest: str
    fingerprint: str
    result: dict[str, Any]
    receipts: dict[str, Any]
    artifacts: dict[str, Any]

    def matches_state(self, state: StateStore, run_id: str, generation: str) -> bool:
        """Recheck writer identity, source snapshot and its sole receipt in one DB cut."""
        key = f"{run_id}:export:default"
        try:
            commit = state.export_commit(key)
            proof = state.checkpoint(run_id, "export_input", key)
            setup = state.checkpoint(run_id, "setup", "setup")
            stored = setup.get("payload") if setup and setup.get("status") == "succeeded" else None
            expected = {"fingerprint": self.fingerprint, "output_receipts": self.receipts}
            return bool(
                isinstance(stored, dict) and stored.get("control_generation") == generation
                and commit and commit.get("run_id") == run_id and commit.get("exporter") == "default"
                and commit.get("status") == "succeeded" and self.result.get("run_id") == run_id
                and json_text(commit.get("result")) == json_text(self.result)
                and proof and proof.get("status") == "succeeded" and json_text(proof.get("payload")) == json_text(expected)
                and self.receipts and state.export_input_digest(run_id) == self.digest
            )
        except (OSError, ValueError, TypeError, RecursionError, sqlite3.Error):
            return False  # No positive proof; never publish a list of guessed paths.

    def matches(self, state: StateStore, run_id: str, workspace: Path, generation: str) -> bool:
        try:
            return bool(
                self.matches_state(state, run_id, generation)
                and verify_artifacts(state, run_id, workspace=workspace) == self.artifacts
                and export_receipts_match(workspace, self.result, self.receipts)
            )
        except (OSError, ValueError, TypeError, RecursionError, sqlite3.Error):
            return False


class DeliveryStoppedError(RuntimeError):
    """The caller stopped this delivery before its success receipt."""

    def __init__(self, cutoff: DeliveryCutoff):
        super().__init__("交付确认前已取消")
        self.cutoff = cutoff


class DeliveryWorkspaceLimitError(ResourceLimitError):
    """This invocation's own staged files could not pass the workspace admission check."""

    def __init__(self, cutoff: DeliveryCutoff, message: str):
        super().__init__(message)
        self.cutoff = cutoff


_current: ContextVar[DeliveryCutoff | None] = ContextVar("delivery_cutoff", default=None)


@dataclass
class DeliveryCutoff:
    state: StateStore
    run_id: str
    control: RunControl
    generation: str
    should_stop: Callable[[], bool] | None
    workspace_bytes_admission: Callable[[int, Path | None], int] | None = field(default=None, kw_only=True, repr=False)
    confirmed: ConfirmedDelivery | None = field(default=None, init=False, repr=False)
    _active: bool = field(default=False, init=False)
    _release_stage: Callable[[], None] | None = field(default=None, init=False, repr=False)

    def retain_until_terminal(self, cleanup: Callable[[], None]) -> None:
        """Retain one known stage owned by this ordinary export invocation."""
        if self._release_stage is not None:
            raise RuntimeError("本次默认交付已有待释放的回滚目录")
        self._release_stage = cleanup

    @property
    def preserving_previous(self) -> bool:
        """This live ordinary writer still owns a verified previous delivery's rollback."""
        return self._release_stage is not None

    def finish_terminal_export(self) -> None:
        cleanup, self._release_stage = self._release_stage, None
        if cleanup is not None:
            cleanup()

    def current_owner(self) -> bool | None:
        owner = self.state.interrupted_run_owner(self.run_id)
        if not owner:
            return owner
        try:
            control = self.control.read()
        except (UnicodeError, RecursionError):
            return False
        return control.get("generation") == self.generation and type(control.get("stop_requested")) is bool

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
        if generation_stopped(self.control.read(), self.generation):
            return True
        if poll and self.should_stop is not None:
            return self.should_stop() or self.stopped(poll=False)
        return False

    def check_staged_workspace(self, *, copy_bytes: int = 0, copy_directory: Path | None = None) -> None:
        if self.workspace_bytes_admission is None:
            return
        self.check()
        try:
            self.workspace_bytes_admission(copy_bytes, copy_directory)
        except ResourceLimitError as exc:
            self.check()
            raise DeliveryWorkspaceLimitError(self, str(exc)) from exc

    def check(self, *, poll: bool = False) -> None:
        if self.stopped(poll=poll):
            raise DeliveryStoppedError(self)
