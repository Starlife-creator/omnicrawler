"""Prepare private JSONL lines during crawling. Only the final snapshot selects rows."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, deque
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from threading import Condition, Thread
from time import monotonic
from typing import Any

from ..quality.delivery_privacy import DeliveryPrivacy
from ..state import StateStore

active_export: ContextVar[LiveExport | None] = ContextVar("live_export", default=None)


def _pack(row: dict[str, Any]) -> bytes:
    return json.dumps(row, ensure_ascii=False, allow_nan=False).encode("utf-8")


class LiveExport:
    """One writer, then one reader. Charge queued and in-service bytes together."""

    def __init__(self, privacy: DeliveryPrivacy, limit: int, stopped: Callable[[], bool],
                 project: Callable[..., Any]) -> None:
        self.privacy = privacy
        self.limit = limit
        self.stopped = stopped
        self.project = project
        self.cancelled = self.saturated = False
        self.skipped = 0
        self.next_poll = monotonic() + 0.05
        self.pending: deque[bytes] = deque()
        self.condition = Condition()
        self.used = self.peak = self.last = self.hits = 0
        self.wait_seconds = 0.0
        self.wait_events = 0
        self.spill_peak = 0
        self.finished = False
        self.error: BaseException | None = None
        # SQLite owns the unnamed, auto-deleted temporary file. No workspace
        # path can redirect the staged rows or replace them before replay.
        self.db = sqlite3.connect("", check_same_thread=False)
        self.worker = Thread(target=self._consume, name="jsonl-export")
        try:
            self.db.execute("PRAGMA cache_size=-2048")
            self.db.execute("CREATE TABLE lines (digest BLOB PRIMARY KEY, line TEXT, counts TEXT)")
            self.page_size = int(self.db.execute("PRAGMA page_size").fetchone()[0])
            self.max_pages = (128 * 1024 * 1024) // self.page_size
            self.worker.start()
        except BaseException:
            self.db.close()
            raise

    def _poll_stop(self) -> bool:
        # Poll on the producer only, outside both the state and queue locks.
        if not self.cancelled and monotonic() >= self.next_poll:
            self.cancelled = self.stopped()
            self.next_poll = monotonic() + 0.05
        return self.cancelled

    def submit(self, state: StateStore, run_id: str) -> None:
        # rowid is only a prefetch cursor. Replacements, deletions and resumed
        # runs are reconciled against the ordered snapshot at publication.
        while not self.saturated and not self.cancelled:
            # A large page can keep the consumer busy without a single wait
            # timeout, or bypass the queue altogether for oversized rows.
            self.check()
            if self._poll_stop():
                return
            with state._lock, closing(state.conn.execute(
                "SELECT rowid AS _cursor, * FROM records WHERE rowid>? AND run_id=? ORDER BY rowid LIMIT 1",
                (self.last, run_id),
            )) as cursor:
                item = cursor.fetchone()
            if item is None:
                return
            row = dict(item)
            self.last = row.pop("_cursor")
            self.enqueue(_pack(row))

    def enqueue(self, payload: bytes) -> None:
        size = len(payload)
        if size > self.limit:
            self.skipped += 1
            return
        waited_at: float | None = None
        try:
            while not self._poll_stop():
                with self.condition:
                    self.check()
                    if self.finished:
                        raise RuntimeError("JSONL export already drained")
                    if self.used + size <= self.limit and len(self.pending) < 256:
                        self.pending.append(payload)
                        self.used += size
                        self.peak = max(self.peak, self.used)
                        self.condition.notify_all()
                        return
                    if waited_at is None:
                        waited_at = monotonic()
                        self.wait_events += 1
                    self.condition.wait(timeout=0.05)
        finally:
            if waited_at is not None:
                self.wait_seconds += monotonic() - waited_at

    def check(self) -> None:
        if self.error is not None:
            raise RuntimeError("JSONL 并行导出失败，未发布本轮交付") from self.error

    def _consume(self) -> None:
        try:
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.pending or self.finished)
                    if not self.pending:
                        return
                    payload = self.pending.popleft()
                self._write(payload)
                with self.condition:
                    self.used -= len(payload)
                    del payload
                    self.condition.notify_all()
        except BaseException as exc:
            with self.condition:
                self.error = exc
                self.condition.notify_all()

    def _write(self, payload: bytes) -> None:
        # Stop prefetch at 128 MiB plus at most one line. The final writer
        # streams all misses directly from the authoritative snapshot.
        pages = int(self.db.execute("PRAGMA page_count").fetchone()[0])
        if self.saturated or pages >= self.max_pages:
            self.saturated = True
            return
        row = json.loads(payload)
        counts: Counter[str] = Counter()
        label, data, evidence = self.project(row, self.privacy, counts)
        del row["data_json"], row["evidence_json"]
        row.update(source_url=label.source_url, data=data, evidence=evidence)
        line = json.dumps(row, ensure_ascii=False, allow_nan=False)
        self.db.execute("INSERT OR REPLACE INTO lines VALUES (?,?,?)",
                        (hashlib.sha256(payload).digest(), line, json.dumps(counts)))
        pages = int(self.db.execute("PRAGMA page_count").fetchone()[0])
        self.spill_peak = max(self.spill_peak, pages * self.page_size)

    def lookup(self, row: dict[str, Any], counts: Counter[str]) -> str | None:
        match = self.db.execute("SELECT line, counts FROM lines WHERE digest=?",
                                (hashlib.sha256(_pack(row)).digest(),)).fetchone()
        if match is None:
            return None
        self.hits += 1
        counts.update(json.loads(match[1]))
        return str(match[0])

    def finish(self, *, discard: bool = False) -> None:
        with self.condition:
            self.finished = True
            if discard:
                self.pending.clear()
            self.condition.notify_all()
        while self.worker.is_alive():
            self.worker.join(0.05)
            if not discard and self.worker.is_alive() and self.stopped():
                self.cancelled = True
                discard = True
                with self.condition:
                    self.pending.clear()
        if not discard:
            self.check()

    @contextmanager
    def replay(self) -> Iterator[None]:
        token = active_export.set(self)
        try:
            yield
        finally:
            active_export.reset(token)

    def close(self) -> None:
        self.finish(discard=True)
        self.db.close()
