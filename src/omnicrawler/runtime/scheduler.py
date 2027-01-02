from __future__ import annotations

import builtins
import json
import logging
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from ..core.run_state import SUCCESS_RUN_STATES, TERMINAL_RUN_STATES, canonical_run_state
from ..core.safe_data import safe_json_loads
from ..services.adaptive_exploration import AdaptiveExploration

_logger = logging.getLogger(__name__)


def adaptive_exploration(groups, **kwargs):
    """Construct the KADAPT deterministic exploration policy for a scheduled crawl."""
    return AdaptiveExploration(groups, **kwargs)

_ClaimDecision = Literal["owned", "disabled", "deferred", "lost"]
_LeaseCheck = Callable[[tuple[bool, str] | None], _ClaimDecision]
_DEFER_SECONDS = 300
_MAX_CLAIM_LIMIT = 2**63 - 1  # Largest integer the SQLite binding can represent.

SCHEMA = """
CREATE TABLE IF NOT EXISTS schedules (
    schedule_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    config_path TEXT NOT NULL,
    interval_seconds INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    next_run_at REAL NOT NULL,
    lease_until REAL,
    lease_token TEXT,
    last_started_at REAL,
    last_finished_at REAL,
    last_status TEXT,
    last_error TEXT,
    conditions_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules(enabled, next_run_at, lease_until);
CREATE TABLE IF NOT EXISTS schedule_outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    state TEXT NOT NULL,
    next_check_at REAL,
    deadline_at REAL,
    created_at REAL NOT NULL,
    UNIQUE(schedule_id, intent_id, state)
);
"""


def validate_claim_limit(value: object) -> int:
    """Never pass a negative LIMIT to SQLite: it means unlimited, not an empty batch."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("领取上限 limit 必须是非负整数；0 表示不领取")
    if value > _MAX_CLAIM_LIMIT:
        raise ValueError(f"领取上限 limit 不能超过 {_MAX_CLAIM_LIMIT}")
    return value


def _executor_outcome(value: Any) -> tuple[str, str]:
    """A generic executor may return a payload; an explicit run status must be terminal."""
    if not isinstance(value, dict) or "status" not in value:
        return "succeeded", ""
    raw = value["status"]
    if not isinstance(raw, str):
        return "failed", "执行器返回的任务状态不是字符串"
    try:
        status = canonical_run_state(raw)
    except ValueError as exc:
        return "failed", str(exc)
    if status not in TERMINAL_RUN_STATES:
        return "failed", f"执行器返回的不是终态：{status}"
    if status not in SUCCESS_RUN_STATES:
        return status, str(value.get("error") or f"执行器返回 {status}")
    return status, ""


class ScheduleStore:
    """Lease-based local scheduler; safe for multiple cron/Task Scheduler processes."""

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.executescript(SCHEMA)
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(schedules)")}
            if "conditions_json" not in columns:
                self.conn.execute("ALTER TABLE schedules ADD COLUMN conditions_json TEXT NOT NULL DEFAULT '{}'")
            if "lease_token" not in columns:
                self.conn.execute("ALTER TABLE schedules ADD COLUMN lease_token TEXT")
        # S2.5.44：并行 run_due 时共享连接的进程内互斥
        self._lock = threading.Lock()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> ScheduleStore:
        return self

    def __exit__(self, *_args) -> None:
        self.close()

    def add(
        self,
        name: str,
        config_path: Path,
        interval_seconds: int,
        *,
        start_at: float | None = None,
        conditions: dict[str, Any] | None = None,
    ) -> str:
        if interval_seconds < 60:
            raise ValueError("Scheduled interval must be at least 60 seconds")
        config_path = config_path.expanduser().resolve()
        if not config_path.is_file():
            raise FileNotFoundError(config_path)
        schedule_id = uuid.uuid4().hex
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO schedules(schedule_id, name, config_path, interval_seconds, next_run_at, conditions_json) VALUES(?,?,?,?,?,?)",
                (
                    schedule_id,
                    name.strip() or config_path.stem,
                    str(config_path),
                    interval_seconds,
                    start_at or time.time(),
                    json.dumps(conditions or {}, ensure_ascii=False),
                ),
            )
        return schedule_id

    def list(self) -> builtins.list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self.conn.execute("SELECT * FROM schedules ORDER BY name, schedule_id")]

    def set_enabled(self, schedule_id: str, enabled: bool) -> None:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE schedules SET enabled=? WHERE schedule_id=?",
                (int(enabled), schedule_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(schedule_id)

    def claim_due(self, *, now: float | None = None, lease_seconds: int = 300, limit: int = 10) -> builtins.list[dict[str, Any]]:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        if validate_claim_limit(limit) == 0:
            return []
        now = time.time() if now is None else now
        claimed: builtins.list[dict[str, Any]] = []
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                rows = self.conn.execute(
                    """
                    SELECT * FROM schedules
                    WHERE enabled=1 AND next_run_at<=? AND (lease_until IS NULL OR lease_until<=?)
                    ORDER BY next_run_at LIMIT ?
                    """,
                    (now, now, limit),
                ).fetchall()
                for row in rows:
                    token = uuid.uuid4().hex
                    self.conn.execute(
                        "UPDATE schedules SET lease_until=?, lease_token=?, last_status='claimed' "
                        "WHERE schedule_id=?",
                        (now + lease_seconds, token, row["schedule_id"]),
                    )
                    claimed.append(dict(row, lease_token=token))
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
        return claimed

    def renew_claim(
        self, schedule_id: str, token: str, *, lease_seconds: int = 300, now: float | None = None,
    ) -> bool:
        with self._lock:
            with self.conn:
                # A contended write may wait past expiry. Check the time only
                # after securing the SQLite writer reservation.
                self.conn.execute("BEGIN IMMEDIATE")
                checked_at = time.time() if now is None else now
                deadline = checked_at + lease_seconds
                cursor = self.conn.execute(
                    "UPDATE schedules SET lease_until=? WHERE schedule_id=? AND lease_token=? AND lease_until>?",
                    (deadline, schedule_id, token, checked_at),
                )
                renewed = cursor.rowcount == 1
            # Committing may also wait for readers in rollback-journal mode.
            return renewed and (now is not None or time.time() < deadline)

    def _admit_claim(
        self, schedule_id: str, token: str, lease_seconds: int, condition: tuple[bool, str],
    ) -> _ClaimDecision:
        """Decide under the same SQLite writer lock as an operator's on/off switch."""
        with self._lock, self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            now = time.time()
            row = self.conn.execute(
                "SELECT enabled FROM schedules WHERE schedule_id=? AND lease_token=? AND lease_until>?",
                (schedule_id, token, now),
            ).fetchone()
            if row is None:
                return "lost"
            allowed, reason = condition
            if row["enabled"] != 1:
                self._release_unstarted(schedule_id, token, "skipped_disabled", "", retry_at=None)
                return "disabled"
            if not allowed:
                self._release_unstarted(schedule_id, token, "waiting_condition", reason, retry_at=now + _DEFER_SECONDS)
                return "deferred"
            deadline = now + lease_seconds
            self.conn.execute(
                "UPDATE schedules SET lease_until=?, last_started_at=?, last_status='running', last_error='' "
                "WHERE schedule_id=? AND lease_token=?",
                (deadline, now, schedule_id, token),
            )
        return "owned" if time.time() < deadline else "lost"

    def _lease_check(self, schedule_id: str, token: str, lease_seconds: int) -> _LeaseCheck:
        """Serialize heartbeat and admission; don't retry a lost or skipped claim."""
        guard = threading.Lock()
        decision: _ClaimDecision = "owned"

        def check(condition: tuple[bool, str] | None) -> _ClaimDecision:
            nonlocal decision
            with guard:
                if decision == "owned":
                    try:
                        if condition is not None:
                            decision = self._admit_claim(schedule_id, token, lease_seconds, condition)
                        elif not self.renew_claim(schedule_id, token, lease_seconds=lease_seconds):
                            decision = "lost"
                    except sqlite3.Error:
                        # Ownership could not be proven; don't launch it or kill
                        # the heartbeat for other claimed schedules.
                        decision = "lost"
                        _logger.warning("Could not verify lease for schedule %s", schedule_id, exc_info=True)
                return decision

        return check

    def finish(
        self, schedule_id: str, *, ok: bool, error: str = "", now: float | None = None,
        lease_token: str | None = None,
    ) -> bool:
        return self._finish_status(
            schedule_id, "succeeded" if ok else "failed", error=error, now=now, lease_token=lease_token,
        )

    def _finish_status(
        self, schedule_id: str, status: str, *, error: str, now: float | None = None,
        lease_token: str | None, intent: dict[str, Any] | None = None,
    ) -> bool:
        now = time.time() if now is None else now
        with self._lock, self.conn:
            cursor = self.conn.execute(
                """
                UPDATE schedules SET lease_until=NULL, lease_token=NULL, last_finished_at=?,
                    last_status=?, last_error=?, next_run_at=? + interval_seconds
                WHERE schedule_id=? AND (? IS NULL OR lease_token=?)
                """,
                (now, status, error[:4000], now, schedule_id, lease_token, lease_token),
            )
            if cursor.rowcount != 1:
                return False
            if intent is not None:
                self._apply_intent_locked(schedule_id, intent, now)
            return True

    def _apply_intent_locked(self, schedule_id: str, directive: dict[str, Any], now: float) -> None:
        allowed = {"waiting", "superseded", "withdrawn", "matched",
                   "expired_no_timely_evidence", "no_future_slot"}
        rows = directive.get("intents") if isinstance(directive, dict) else None
        if not isinstance(rows, list) or not rows:
            raise ValueError("schedule intent directive requires intents")
        deadline_at = None
        raw_deadline = directive.get("deadline_at")
        if raw_deadline is not None:
            parsed = datetime.fromisoformat(str(raw_deadline))
            if parsed.tzinfo is None:
                raise ValueError("schedule intent deadline requires timezone")
            deadline_at = parsed.timestamp()
        latest = None
        latest_next = None
        for item in rows:
            if (not isinstance(item, dict) or not isinstance(item.get("id"), str)
                    or not item["id"] or item.get("state") not in allowed):
                raise ValueError("invalid schedule intent")
            next_at = item.get("next_check_at")
            next_epoch = None
            if next_at is not None:
                parsed_next = datetime.fromisoformat(str(next_at))
                if parsed_next.tzinfo is None:
                    raise ValueError("schedule intent next check requires timezone")
                next_epoch = parsed_next.timestamp()
            if item["state"] == "waiting":
                if next_epoch is None or (deadline_at is not None and next_epoch > deadline_at + 1e-6):
                    raise ValueError("schedule intent needs an in-deadline next check")
            self.conn.execute(
                "INSERT OR IGNORE INTO schedule_outbox(schedule_id,intent_id,state,next_check_at,deadline_at,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (schedule_id, item["id"], item["state"], next_epoch, deadline_at, now),
            )
            latest = item
            latest_next = next_epoch
        if latest is None:
            raise ValueError("missing schedule intent")
        if latest["state"] == "waiting":
            if latest_next is None:
                raise ValueError("waiting schedule intent needs next check")
            self.conn.execute(
                "UPDATE schedules SET enabled=1, next_run_at=?, last_status='agenda_waiting', last_error='' "
                "WHERE schedule_id=?",
                (latest_next, schedule_id),
            )
        else:
            self.conn.execute(
                "UPDATE schedules SET enabled=0, last_status=?, last_error=? WHERE schedule_id=?",
                ("agenda_" + latest["state"], latest["state"], schedule_id),
            )

    def _release_unstarted(
        self, schedule_id: str, token: str | None, status: str, reason: str, *, retry_at: float | None,
    ) -> bool:
        # Caller holds the writer transaction. No retry_at means leave the
        # existing due time alone so re-enabling does not discard this slot.
        cursor = self.conn.execute(
            "UPDATE schedules SET lease_until=NULL, lease_token=NULL, last_status=?, "
            "last_error=?, next_run_at=COALESCE(?, next_run_at) "
            "WHERE schedule_id=? AND (? IS NULL OR lease_token=?)",
            (status, reason[:4000], retry_at, schedule_id, token, token),
        )
        return cursor.rowcount == 1

    def defer(
        self, schedule_id: str, reason: str, *, seconds: int = _DEFER_SECONDS, lease_token: str | None = None,
    ) -> bool:
        with self._lock, self.conn:
            return self._release_unstarted(
                schedule_id, lease_token, "waiting_condition", reason, retry_at=time.time() + max(60, seconds),
            )

    def run_due(
        self, executor: Callable[[Path], Any], *, limit: int = 10, lease_seconds: int = 300,
    ) -> builtins.list[dict[str, Any]]:
        from concurrent.futures import ThreadPoolExecutor

        schedules = self.claim_due(limit=limit, lease_seconds=lease_seconds)
        if not schedules:
            return []
        checks = [
            self._lease_check(schedule["schedule_id"], schedule["lease_token"], lease_seconds)
            for schedule in schedules
        ]
        heartbeat_stop = threading.Event()

        def heartbeat() -> None:
            while not heartbeat_stop.wait(lease_seconds / 3):
                for check in checks:
                    if heartbeat_stop.is_set():
                        return
                    check(None)

        ticker = threading.Thread(target=heartbeat, name="schedule-lease-heartbeat", daemon=True)
        ticker.start()
        try:
            with ThreadPoolExecutor(max_workers=min(len(schedules), 8)) as pool:
                futures = [
                    pool.submit(self._run_one, schedule, executor, check=check)
                    for schedule, check in zip(schedules, checks, strict=True)
                ]
                return [future.result() for future in futures]
        finally:
            heartbeat_stop.set()
            ticker.join()

    def _run_one(
        self, schedule: dict[str, Any], executor: Callable[[Path], Any], *, check: _LeaseCheck,
    ) -> dict[str, Any]:
        from .schedule_conditions import evaluate_conditions

        token = schedule["lease_token"]
        schedule_id = schedule["schedule_id"]
        lost = {"schedule_id": schedule_id, "ok": False, "error": "Schedule lease no longer owned"}
        if check(None) == "lost":
            return lost
        config_path = Path(schedule["config_path"])
        try:
            # The schema already supplies {} for a genuinely unconstrained job.
            # An unreadable value must not grant the same permission to launch.
            conditions = safe_json_loads(schedule.get("conditions_json"))
            allowed, reason = evaluate_conditions(conditions)
        except Exception as exc:
            # Keep an unexpected decoder / OS probe failure local to this job;
            # storage or lease failures outside this boundary still propagate.
            _logger.warning("调度 %s 无法检查运行条件：%s", schedule_id, type(exc).__name__)
            allowed, reason = False, "无法检查运行条件，本次任务未启动"
        # The condition checks can block. Revalidate immediately before any
        # deferred update or executor launch; finish alone is too late.
        decision = check((allowed, reason))
        if decision == "disabled":
            return {"schedule_id": schedule_id, "ok": True, "skipped": True, "status": "skipped_disabled"}
        if decision == "lost":
            return lost
        if decision == "deferred":
            return {
                "schedule_id": schedule["schedule_id"], "ok": True, "deferred": True, "reason": reason,
            }
        try:
            # This is a prelaunch check, not cancellation or fencing of an
            # already-running injected executor.
            value = executor(config_path)
        except Exception as exc:
            if not self.finish(schedule_id, ok=False, error=f"{type(exc).__name__}: {exc}", lease_token=token):
                return lost
            return {"schedule_id": schedule_id, "ok": False, "status": "failed", "error": str(exc)}
        status, error = _executor_outcome(value)
        directive = value.get("schedule_intent") if isinstance(value, dict) else None
        try:
            finished = self._finish_status(schedule_id, status, error=error, lease_token=token,
                                           intent=directive)
        except (TypeError, ValueError) as exc:
            return {"schedule_id": schedule_id, "ok": False, "status": "failed",
                    "error": f"invalid schedule intent: {exc}"}
        if not finished:
            return lost
        result = {"schedule_id": schedule_id, "ok": status in SUCCESS_RUN_STATES, "status": status, "result": value}
        if error:
            result["error"] = error
        return result
