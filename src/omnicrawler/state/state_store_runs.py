"""StateStore 的「运行生命周期与导出」域 —— 从 state_store.py 抽出的 Mixin（P1-3 第三批）。

含两族语义相近的方法：
- run 生命周期：``start_run`` / ``finish_run`` / ``transition_run`` /
  ``recover_incomplete_runs`` / ``latest_run`` / ``list_runs`` / ``run_events`` / ``run_stages``
- 检查点与导出：``save_checkpoint`` / ``checkpoint`` / ``begin_export`` /
  ``finish_export`` / ``fail_export`` / ``export_commit``

宿主共享方法 ``_require_run_id`` 经 TYPE_CHECKING 声明。
"""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Any

from ..core.extraction_diagnostic import empty_extraction_diagnostic
from ..core.run_state import (
    TERMINAL_RUN_STATES,
    canonical_run_state,
    require_transition,
)
from ..core.utils import json_text, utcnow
from ..runtime.run_control import DeliveryClaim
from .task_request_head import KEY as REQUEST_SCOPE_KEY
from .task_request_head import STAGE as REQUEST_SCOPE_STAGE
from .task_request_head import read_head, read_task_body_usage

if TYPE_CHECKING:
    import sqlite3


class RunsMixin:
    """run 生命周期 + 检查点/导出域。"""

    # ---- 宿主契约 ----
    conn: sqlite3.Connection
    working_records_enabled: bool = False
    _lock: Any

    if TYPE_CHECKING:
        @staticmethod
        def _require_run_id(run_id: str | None) -> str | None: ...
    def start_run(
        self, project_name: str, config_path: str, *, task_id: str = "", resume: bool = False,
        initial_egress_budget: dict[str, Any] | None = None,
        _template_launch_details: dict[str, Any] | None = None,
    ) -> str:
        run_id = uuid.uuid4().hex
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO runs(run_id, project_name, config_path, started_at, status) VALUES(?,?,?,?,?)",
                (run_id, project_name, config_path, utcnow(), "pending"),
            )
            if self.working_records_enabled:
                self.conn.execute(
                    "INSERT INTO working_record_streams(run_id,stream_id) VALUES(?,?)",
                    (run_id, uuid.uuid4().hex),
                )
            # The host launch observation accompanies creation, not a later callback or summary.
            details = json_text({"verified_template_launch": _template_launch_details}) if _template_launch_details else "{}"
            self.conn.execute(
                "INSERT INTO run_state_events(run_id, from_state, to_state, reason, details_json, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (run_id, "pending", "running", "start", details, utcnow()),
            )
            self.conn.execute("UPDATE runs SET status='running' WHERE run_id=?", (run_id,))
            self.conn.execute(
                "INSERT INTO run_identities(run_id, task_key) VALUES(?,?)",
                (run_id, "id:" + task_id if task_id else "legacy:" + project_name),
            )
            if initial_egress_budget is not None:
                # One commit with the new identity, before any authorization is possible.
                self.conn.execute(
                    "INSERT INTO stage_checkpoints(run_id,stage,idempotency_key,status,payload_json,updated_at) "
                    "VALUES(?,'egress_budget','task','succeeded',?,?)",
                    (run_id, json_text(initial_egress_budget), utcnow()),
                )
            if resume:
                # Only an explicit resume under the pipeline lease takes over
                # the old queue. Keep the interrupted history, never call it a success.
                old = self.conn.execute(
                    "SELECT r.run_id,r.status FROM runs r JOIN run_identities i USING(run_id) "
                    "WHERE r.run_id<>? AND r.config_path=? AND i.task_key=? "
                    "AND r.status IN ('running','paused','retrying')",
                    (run_id, config_path, "id:" + task_id if task_id else "legacy:" + project_name),
                ).fetchall()
                for previous in old:
                    stamp = utcnow()
                    self.conn.execute(
                        "UPDATE runs SET status='cancelled',finished_at=?,"
                        "summary_json=json_set(COALESCE(summary_json,'{}'),'$.resumed_by',?) WHERE run_id=?",
                        (stamp, run_id, previous["run_id"]),
                    )
                    self.conn.execute(
                        "INSERT INTO run_state_events(run_id,from_state,to_state,reason,details_json,created_at) "
                        "VALUES(?,?,'cancelled','superseded_by_resume',?,?)",
                        (previous["run_id"], previous["status"], json_text({"resumed_by": run_id}), stamp),
                    )
        return run_id

    def finish_run(
        self, run_id: str, status: str, summary: dict[str, Any], *,
        delivery_claim: DeliveryClaim | None = None,
        verify_delivery_state: Callable[[], bool] | None = None,
    ) -> None:
        self._require_run_id(run_id)
        target = canonical_run_state(status)
        if target not in TERMINAL_RUN_STATES:
            raise ValueError(f"完成任务必须使用终态: {target}")
        if (delivery_claim is None) != (verify_delivery_state is None) or (
            delivery_claim is not None and target != "succeeded"
        ):
            raise ValueError("缺少成功交付的终态复核条件")
        with self._export_write(delivery_claim):
            if verify_delivery_state is not None:
                # The verifier is host-owned and database-only; file proof precedes this transaction.
                self.conn.execute("BEGIN IMMEDIATE")
                owner = self.conn.execute(
                    "SELECT rowid=(SELECT MAX(rowid) FROM runs) FROM runs WHERE run_id=? AND status='running'",
                    (run_id,),
                ).fetchone()
                if not owner or not owner[0] or not verify_delivery_state():
                    raise ValueError("不能重新确认本次交付，未提交运行终态")
            row = self.conn.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"运行不存在: {run_id}")
            current, target = require_transition(str(row["status"]), target)
            self.conn.execute(
                "UPDATE runs SET finished_at=?, status=?, summary_json=? WHERE run_id=?",
                (utcnow(), target, json_text(summary), run_id),
            )
            if current != target:
                self.conn.execute(
                    "INSERT INTO run_state_events(run_id, from_state, to_state, reason, details_json, created_at) "
                    "VALUES(?,?,?,?,?,?)",
                    (run_id, current, target, "finish", json_text(summary), utcnow()),
                )

    def save_page_markdown_receipt(self, run_id: str, receipt: dict[str, Any]) -> None:
        """Update only the opted-in handoff; do not re-finish or reclassify the run."""
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE runs SET summary_json=json_set(summary_json,'$.page_markdown',json(?)) "
                "WHERE run_id=? AND status IN ('succeeded','partial_success') AND "
                "json_extract(summary_json,'$.page_markdown.status') IN ('pending','failed')",
                (json_text(receipt), run_id),
            )
            if cursor.rowcount != 1:
                raise ValueError("此运行没有待完成或失败的正文交付")

    def transition_run(
        self,
        run_id: str,
        target: str,
        *,
        reason: str = "manual",
        details: dict[str, Any] | None = None,
    ) -> str:
        self._require_run_id(run_id)
        with self._lock, self.conn:
            row = self.conn.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"运行不存在: {run_id}")
            current, target = require_transition(str(row["status"]), target)
            if current == target:
                return target
            self.conn.execute("UPDATE runs SET status=? WHERE run_id=?", (target, run_id))
            self.conn.execute(
                "INSERT INTO run_state_events(run_id, from_state, to_state, reason, details_json, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (run_id, current, target, reason, json_text(details or {}), utcnow()),
            )
            return target

    def incomplete_runs(self) -> list[dict[str, Any]]:
        # A legacy resume created a fresh run but did not link its predecessor.
        # Suppress only a retrying row with positive evidence of a later, fully
        # successful resume of the SAME config and task. A normal later run,
        # another task, a failed resume or a live running/paused row is not proof.
        with self._lock:
            rows = self.conn.execute(
                "SELECT r.run_id,r.status FROM runs r LEFT JOIN run_identities i USING(run_id) "
                "WHERE r.status IN ('running','paused','retrying') AND NOT (r.status='retrying' AND EXISTS ("
                "SELECT 1 FROM runs n JOIN stage_checkpoints c ON n.run_id=c.run_id "
                "LEFT JOIN run_identities ni ON ni.run_id=n.run_id "
                "WHERE n.rowid>r.rowid AND n.status='succeeded' AND n.config_path=r.config_path "
                "AND COALESCE(ni.task_key,'legacy:'||n.project_name)=COALESCE(i.task_key,'legacy:'||r.project_name) "
                "AND c.stage='setup' AND c.idempotency_key='setup' AND c.status='succeeded' "
                "AND json_type(c.payload_json,'$.resume')='true')) ORDER BY r.started_at,r.rowid"
            ).fetchall()
        return [dict(row) for row in rows]

    def recover_incomplete_runs(self, *, stale_seconds: float = 0.0) -> list[str]:
        """Move crash-interrupted runs to retrying without claiming they succeeded.

        FINAL-D3：提供可选的陈旧阈值门控 ``stale_seconds``——仅当多进程共享
        同一 state 库、且需保护存活进程的 in_progress 行时才显式传入（如 3600）。
        默认 0 = 无差别重置，保持恢复中心"崩溃后立即抢救"的原始语义
        （桌面单人场景的恢复动作总是紧跟崩溃发生，阈值反而会挡住正主）。
        """
        from datetime import UTC, datetime, timedelta

        recovered: list[str] = []
        with self._lock, self.conn:
            rows = self.incomplete_runs()
            for row in rows:
                current = str(row["status"])
                if current == "paused":
                    self.conn.execute("UPDATE runs SET status='running' WHERE run_id=?", (row["run_id"],))
                    self.conn.execute(
                        "INSERT INTO run_state_events(run_id, from_state, to_state, reason, details_json, created_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (row["run_id"], "paused", "running", "crash_recovery", "{}", utcnow()),
                    )
                    current = "running"
                if current == "running":
                    target = "retrying"
                    self.conn.execute("UPDATE runs SET status=? WHERE run_id=?", (target, row["run_id"]))
                    self.conn.execute(
                        "INSERT INTO run_state_events(run_id, from_state, to_state, reason, details_json, created_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (row["run_id"], current, target, "crash_recovery", "{}", utcnow()),
                    )
                recovered.append(str(row["run_id"]))
                self.conn.execute(
                    "UPDATE export_commits SET status='retrying', updated_at=? "
                    "WHERE run_id=? AND status='running'",
                    (utcnow(), row["run_id"]),
                )
            stale_cutoff = (
                datetime.now(UTC) - timedelta(seconds=max(0.0, float(stale_seconds)))
            ).isoformat(timespec="microseconds")
            self.conn.execute(
                "UPDATE frontier SET status='pending', updated_at=? "
                "WHERE status='in_progress' AND updated_at<=?",
                (utcnow(), stale_cutoff),
            )
        return recovered

    def task_egress_usage(
        self, task_id: str, config_path: str, cap: int, body_cap: int | None,
    ) -> tuple[int, int | None]:
        """Return request usage and optional body usage from the authoritative task head."""
        with self._lock:
            head = read_head(self.conn)
            # SQLite can walk the rowid b-tree backward directly. Only the
            # opt-in body scope reads a predecessor; do not search for a valid
            # older receipt when the immediately preceding one is unusable.
            recent = self.conn.execute(
                "SELECT run_id FROM runs ORDER BY rowid DESC LIMIT ?",
                (2 if body_cap is not None else 1,),
            ).fetchall()
            if head is None:
                if recent or self.conn.execute("SELECT 1 FROM frontier LIMIT 1").fetchone():
                    raise ValueError("缺少任务级请求额度位置回执；只能在独立新工作区启用")
                return 0, 0 if body_cap is not None else None
            anchor, run_id = head
            if not recent or recent[0][0] != run_id:
                raise ValueError("任务级请求额度位置与最新运行不一致")
            predecessor = str(recent[1][0]) if len(recent) == 2 else None
            if body_cap is not None and ((anchor == run_id) != (predecessor is None)):
                raise ValueError("任务级响应正文额度锚点与立即上一轮不一致")
            owners = {anchor, run_id}
            if predecessor is not None:
                owners.add(predecessor)
            for owner_id in owners:
                owner = self.conn.execute(
                    "SELECT i.task_key,r.config_path FROM run_identities i JOIN runs r USING(run_id) WHERE r.run_id=?",
                    (owner_id,),
                ).fetchone()
                if owner is None or tuple(owner) != ("id:" + task_id, config_path):
                    raise ValueError("此工作区已绑定其他任务或配置；新任务请使用独立工作区")
            payload = self._task_egress_receipt(run_id, cap, strict_version=body_cap is not None)
            body_used = read_task_body_usage(payload, body_cap)
            if predecessor is not None:
                previous = self._task_egress_receipt(predecessor, cap, strict_version=True)
                previous_body = read_task_body_usage(previous, body_cap)
                if body_used is None or previous_body is None or body_used < previous_body:
                    raise ValueError("任务级响应正文额度使用量早于立即上一轮")
                if anchor != predecessor:
                    first = self._task_egress_receipt(anchor, cap, strict_version=True)
                    first_body = read_task_body_usage(first, body_cap)
                    if first_body is None or previous_body < first_body:
                        raise ValueError("任务级响应正文额度上一轮使用量早于工作区锚点")
            elif anchor != run_id:
                # Retain the request-only scope's existing compatibility: it
                # must not disable a body-scoped anchor, but has no body floor.
                anchor_receipt = self.checkpoint(anchor, "egress_budget", "task")
                first_payload = (
                    anchor_receipt["payload"] if anchor_receipt and anchor_receipt["status"] == "succeeded" else None
                )
                if isinstance(first_payload, dict):
                    read_task_body_usage(first_payload, body_cap)
            return int(payload["requests"]), body_used

    def _task_egress_receipt(self, run_id: str, cap: int, *, strict_version: bool) -> dict[str, Any]:
        receipt = self.checkpoint(run_id, "egress_budget", "task")
        payload = receipt["payload"] if receipt else None
        if (receipt is None or receipt["status"] != "succeeded" or not isinstance(payload, dict)
                or payload.get("request_scope") != "task" or payload.get("version") != 1
                or (strict_version and type(payload.get("version")) is not int)
                or type(payload.get("maximum_requests")) is not int
                or type(payload.get("requests")) is not int or not 0 <= payload["requests"] <= cap):
            raise ValueError("任务级请求额度回执无效")
        if payload["maximum_requests"] != cap:
            raise ValueError("不能修改已生效的任务级请求额度上限")
        return payload


    def advance_task_request_head(self, run_id: str) -> None:
        """Point to the new run inside the existing transaction; no duplicate counters."""
        with self._lock:
            if not self.conn.in_transaction:
                raise RuntimeError("任务级请求额度位置必须和运行在同一事务提交")
            head = read_head(self.conn)
            anchor = head[0] if head is not None else run_id
            self.save_checkpoint(anchor, REQUEST_SCOPE_STAGE, REQUEST_SCOPE_KEY, {"run_id": run_id})

    def previous_task_budget(
        self, project_name: str, config_path: str, task_id: str, *, required: bool, stream_scope: str = "",
    ) -> dict[str, Any] | None:
        """Check queue custody before start_run can append a new identity."""
        with self._lock:
            row = self.conn.execute(
                "SELECT r.run_id, i.task_key, r.config_path, r.status FROM runs r "
                "LEFT JOIN run_identities i USING(run_id) ORDER BY r.rowid DESC LIMIT 1"
            ).fetchone()
            if row is None:
                if required and self.conn.execute("SELECT 1 FROM frontier LIMIT 1").fetchone():
                    raise ValueError("无法确认旧队列归属，拒绝续跑")
                return None
            receipt = self.checkpoint(row[0], "egress_budget", "task")
            if not required and not receipt:
                return None
            expected = "id:" + task_id if task_id else "legacy:" + project_name
            if row[1] != expected or row[2] != config_path:
                raise ValueError("无法确认旧队列归属，拒绝续跑")
            if not receipt or receipt["status"] != "succeeded":
                raise ValueError("缺少上次运行的额度回执，无法安全续跑")
            if row[3] not in {"succeeded", "partial_success"} and self.conn.execute(
                "SELECT 1 FROM records WHERE run_id=? LIMIT 1", (row[0],),
            ).fetchone():
                raise ValueError("上次运行有未交付记录，不能仅交付剩余页。请保留原工作区并在新工作区完整运行。")
            budget = dict(receipt["payload"])
            if budget.get("stream_scope", "") != stream_scope:
                raise ValueError("上次运行的流式来源或提取范围不一致，拒绝续跑")
            if stream_scope:
                window = self.checkpoint(row[0], "stream_budget", "stream_budget")
                if row[3] not in {"succeeded", "partial_success"} or not window or window["status"] != "succeeded":
                    raise ValueError("上次流式窗口未确认，无法安全恢复事件预算")
                budget["window"] = window["payload"]
            return budget

    def latest_local_seed_admission(self) -> tuple[str, str | None, str | None, str] | None:
        """Newest explicit native-file admission: status, selection digest, task key and config path."""
        with self._lock:
            row = self.conn.execute(
                "SELECT c.status,json_extract(c.payload_json,'$.sha256'),i.task_key,r.config_path "
                "FROM stage_checkpoints c JOIN runs r USING(run_id) LEFT JOIN run_identities i USING(run_id) "
                "WHERE c.stage='local_seed_admission' AND c.idempotency_key='selection-v1' "
                "ORDER BY r.rowid DESC LIMIT 1"
            ).fetchone()
            return (str(row[0]), row[1], row[2], str(row[3])) if row is not None else None

    def save_checkpoint(
        self,
        run_id: str,
        stage: str,
        idempotency_key: str,
        payload: dict[str, Any],
        *,
        status: str = "succeeded",
    ) -> None:
        self._require_run_id(run_id)
        if not stage.strip() or not idempotency_key.strip():
            raise ValueError("stage和idempotency_key不能为空")
        with self._lock, self.conn:
            self.conn.execute(
                """
                INSERT INTO stage_checkpoints(run_id, stage, idempotency_key, status, payload_json, updated_at)
                VALUES(?,?,?,?,?,?)
                ON CONFLICT(run_id, stage, idempotency_key) DO UPDATE SET
                    status=excluded.status, payload_json=excluded.payload_json, updated_at=excluded.updated_at
                """,
                (run_id, stage, idempotency_key, status, json_text(payload), utcnow()),
            )

    @contextmanager
    def observed_step(self, run_id: str, stage: str, step_id: str, *, parent_id: str = "") -> Iterator[dict[str, Any]]:
        """Persist real boundaries; an interrupted process leaves an observed running step."""
        started = utcnow()
        clock = time.monotonic()
        payload: dict[str, Any] = {"step_id": f"{stage}:{step_id}", "parent_id": parent_id, "started_at": started}
        key = "step:" + step_id
        self.save_checkpoint(run_id, stage, key, payload, status="running")
        outcome: dict[str, Any] = {}
        status = "succeeded"
        try:
            yield outcome
        except BaseException as exc:
            status = "failed"
            payload["error_type"] = type(exc).__name__
            raise
        finally:
            # Only scalar summaries are retained; credentials and full content
            # have no place in the step ledger.
            for name in ("records", "files", "output_bytes", "response_bytes", "http_status", "discovered", "rejected", "enqueued", "duplicates", "pages_seen"):
                if type(outcome.get(name)) is int and outcome[name] >= 0:
                    payload[name] = outcome[name]
            for name in ("cursor_sha256", "next_cursor_sha256", "next_request_sha256"):
                value = outcome.get(name)
                if isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value):
                    payload[name] = value
            if stage == "fetch" and outcome.get("builtin_http_get") is True:
                payload["builtin_http_get"] = True
            if stage == "fetch" and status == "succeeded" and outcome.get("browser_egress_budget_blocked") is True:
                payload["browser_egress_budget_blocked"] = True
            if stage == "extract":
                digest, retention = outcome.get("input_content_sha256"), outcome.get("input_material")
                if (isinstance(digest, str) and len(digest) == 64
                        and all(char in "0123456789abcdef" for char in digest)
                        and retention in ("local_archive_written", "no_local_archive")):
                    payload["input_content_sha256"] = digest
                    payload["input_material"] = retention
            if stage == "extract" and outcome.get("builtin_json") is True:
                payload["builtin_json"] = True
            if (stage == "extract" and status == "succeeded" and outcome.get("builtin_html") is True
                    and payload.get("input_material") == "local_archive_written"):
                payload["builtin_html"] = True
            if outcome.get("pagination_kind") == "cursor":
                payload["pagination_kind"] = "cursor"
            if stage == "extract" and outcome.get("collection_state") == "confirmed_empty":
                payload["collection_state"] = "confirmed_empty"
            if stage == "extract" and outcome.get("collection_state") == "no_match":
                payload["collection_state"] = "no_match"
                payload["extraction_diagnostic"] = empty_extraction_diagnostic(outcome["extraction_diagnostic"])
            reason = outcome.get("stop_reason")
            if isinstance(reason, str) and reason in {
                "discovery_disabled", "depth_limit", "invalid_pagination_response", "unsupported_cursor_type",
                "no_next_value", "invalid_next_url", "repeated_continuation", "pagination_history_limit", "next_request_generated",
            }:
                payload["stop_reason"] = outcome["stop_reason"]
            payload.update(finished_at=utcnow(), duration_seconds=max(0.0, time.monotonic() - clock))
            self.save_checkpoint(run_id, stage, key, payload, status=status)

    def browser_budget_blocked(self, run_id: str) -> bool:
        """Only confirmed fetch observations for this run affect coverage."""
        self._require_run_id(run_id)
        with self._lock:
            rows = self.conn.execute(
                "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='fetch' "
                "AND status='succeeded' AND instr(payload_json, 'browser_egress_budget_blocked') > 0",
                (run_id,),
            )
            return any(json.loads(row[0]).get("browser_egress_budget_blocked") is True for row in rows)

    def checkpoint(self, run_id: str, stage: str, idempotency_key: str) -> dict[str, Any] | None:
        self._require_run_id(run_id)
        with self._lock:
            row = self.conn.execute(
                "SELECT status, payload_json, updated_at FROM stage_checkpoints "
                "WHERE run_id=? AND stage=? AND idempotency_key=?",
                (run_id, stage, idempotency_key),
            ).fetchone()
        if row is None:
            return None
        return {
            "status": row["status"],
            "payload": json.loads(row["payload_json"]),
            "updated_at": row["updated_at"],
        }

    def begin_export(
        self, run_id: str, exporter: str, idempotency_key: str, *, force: bool = False,
    ) -> bool:
        self._require_run_id(run_id)
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "INSERT OR IGNORE INTO export_commits(idempotency_key, run_id, exporter, status, result_json, updated_at) "
                "VALUES(?,?,?,?,?,?)",
                (idempotency_key, run_id, exporter, "running", "{}", utcnow()),
            )
            if cursor.rowcount > 0:
                return True
            if force:
                # A failed refresh must not destroy the last successful receipt. Keep one bounded
                # history slot (not a claim that its artifact is still current/on disk).
                self.conn.execute(
                    "INSERT INTO stage_checkpoints(run_id,stage,idempotency_key,status,payload_json,updated_at) "
                    "SELECT run_id,'previous_export_success',idempotency_key,status,result_json,updated_at "
                    "FROM export_commits WHERE idempotency_key=? AND run_id=? AND exporter=? AND status='succeeded' "
                    "ON CONFLICT(run_id,stage,idempotency_key) DO UPDATE SET "
                    "payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                    (idempotency_key, run_id, exporter),
                )
                # S2.5.2：reprocess 强制刷新——已成功的提交也降回 running 重新导出
                cursor = self.conn.execute(
                    "UPDATE export_commits SET status='running', updated_at=? "
                    "WHERE idempotency_key=? AND run_id=? AND exporter=? "
                    "AND status IN ('failed','retrying','succeeded')",
                    (utcnow(), idempotency_key, run_id, exporter),
                )
            else:
                cursor = self.conn.execute(
                    "UPDATE export_commits SET status='running', updated_at=? "
                    "WHERE idempotency_key=? AND run_id=? AND exporter=? AND status IN ('failed','retrying')",
                    (utcnow(), idempotency_key, run_id, exporter),
                )
            return cursor.rowcount > 0

    def export_input_digest(self, run_id: str) -> str:
        """Fingerprint the database inputs consumed by the default delivery."""
        with self._lock:
            started = not self.conn.in_transaction
            if started:
                self.conn.execute("BEGIN")
            try:
                digest = hashlib.sha256()
                for table in ("records", "responses", "errors", "artifacts", "quality_stats",
                              "semantic_changes", "runs"):
                    digest.update(table.encode("ascii"))
                    for row in self.conn.execute(
                        f"SELECT * FROM {table} WHERE run_id=? ORDER BY rowid", (run_id,),
                    ):
                        digest.update(json_text(dict(row)).encode("utf-8"))
                        digest.update(b"\n")
                # Delivery summaries explicitly describe workspace-wide totals/frontier.
                for row in self.conn.execute(
                    "SELECT status,COUNT(*) n FROM frontier GROUP BY status ORDER BY status",
                ):
                    digest.update(json_text(dict(row)).encode("utf-8"))
                count = self.conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
                digest.update(str(count).encode("ascii"))
                return digest.hexdigest()
            finally:
                if started:
                    self.conn.rollback()  # End only our own read snapshot.

    @contextmanager
    def _export_write(self, claim: DeliveryClaim | None) -> Iterator[None]:
        with self._lock:
            if claim is not None and self.conn.in_transaction:
                raise RuntimeError("不能在外层事务中确认本次交付")
            # Reverse exit order: commit or roll back before releasing the claim.
            with ExitStack() as tail, self.conn:
                yield
                if claim is not None:
                    # No waiting for a control writer under SQLite, nor SQLite
                    # busy-handler sleeps while a control writer waits on us.
                    timeout = int(self.conn.execute("PRAGMA busy_timeout").fetchone()[0])
                    tail.callback(self.conn.execute, f"PRAGMA busy_timeout={timeout}")
                    self.conn.execute("PRAGMA busy_timeout=0")
                    tail.enter_context(claim.hold())

    def finish_export(
        self, idempotency_key: str, result: dict[str, Any], *,
        state_digest: str | None = None, input_fingerprint: str | None = None,
        output_receipts: dict[str, Any] | None = None,
        delivery_claim: DeliveryClaim | None = None,
    ) -> None:
        with self._export_write(delivery_claim):
            if state_digest is not None:
                # Serialize the final freshness check with edits on other connections.
                if not self.conn.in_transaction:
                    self.conn.execute("BEGIN IMMEDIATE")
                commit = self.conn.execute(
                    "SELECT run_id FROM export_commits WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if commit is None or self.export_input_digest(commit["run_id"]) != state_digest:
                    raise ValueError("导出过程中记录或交付数据已变化，请重新导出；本次不能标记为最新交付")
            cursor = self.conn.execute(
                "UPDATE export_commits SET status='succeeded', result_json=?, updated_at=? "
                "WHERE idempotency_key=? AND status='running'",
                (json_text(result), utcnow(), idempotency_key),
            )
            if cursor.rowcount != 1:
                raise ValueError("导出提交不存在、已完成或状态无效")
            if input_fingerprint is not None:
                self.conn.execute(
                    "INSERT INTO stage_checkpoints(run_id,stage,idempotency_key,status,payload_json,updated_at) "
                    "SELECT run_id,'export_input',idempotency_key,'succeeded',?,? FROM export_commits "
                    "WHERE idempotency_key=? ON CONFLICT(run_id,stage,idempotency_key) DO UPDATE SET "
                    "status=excluded.status,payload_json=excluded.payload_json,updated_at=excluded.updated_at",
                    (json_text({"fingerprint": input_fingerprint, "output_receipts": output_receipts}), utcnow(), idempotency_key),
                )

    def fail_export(self, idempotency_key: str, error: str) -> None:
        with self._lock, self.conn:
            cursor = self.conn.execute(
                "UPDATE export_commits SET status='failed', result_json=?, updated_at=? "
                "WHERE idempotency_key=? AND status='running'",
                (json_text({"error": error[:4000]}), utcnow(), idempotency_key),
            )
            if cursor.rowcount != 1:
                raise ValueError("导出提交不存在或状态无效")

    def export_receipt_status(self, idempotency_key: str) -> str | None:
        """Indexed status-only lookup; diagnostics do not need plugin payloads or cached artifacts."""
        with self._lock:
            row = self.conn.execute(
                "SELECT status FROM export_commits WHERE idempotency_key=?", (idempotency_key,),
            ).fetchone()
        return str(row["status"]) if row is not None else None

    def export_commit(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute(
                "SELECT run_id, exporter, status, result_json, updated_at FROM export_commits "
                "WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
        if row is None:
            return None
        result = {
            "run_id": row["run_id"],
            "exporter": row["exporter"],
            "status": row["status"],
            "result": json.loads(row["result_json"]),
            "updated_at": row["updated_at"],
        }
        if row["status"] == "failed":
            good = self.checkpoint(row["run_id"], "previous_export_success", idempotency_key)
            if good is not None:
                result["previous_success"] = good["payload"]
        return result

    def interrupted_run_owner(self, run_id: str) -> bool | None:
        """True only for the latest live writer; never re-finish a terminal run."""
        self._require_run_id(run_id)
        with self._lock:
            if self.conn.in_transaction:
                return None
            row = self.conn.execute(
                "SELECT rowid=(SELECT MAX(rowid) FROM runs) FROM runs WHERE run_id=? AND status='running'",
                (run_id,),
            ).fetchone()
        return bool(row[0]) if row else None

    def latest_run(self) -> dict[str, Any] | None:
        with self._lock:
            row = self.conn.execute("SELECT * FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def list_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        """最近运行列表（按开始时间倒序），供只读检视/时间线选择。"""
        limit = max(1, int(limit))
        with self._lock:
            rows = self.conn.execute(
                "SELECT run_id, project_name, status, started_at, finished_at "
                "FROM runs ORDER BY started_at DESC, rowid DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def run_events(self, run_id: str) -> list[dict[str, Any]]:
        """指定运行的状态迁移事件（时间线），按发生时间升序。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT from_state, to_state, reason, details_json, created_at "
                "FROM run_state_events WHERE run_id=? ORDER BY created_at ASC, rowid ASC",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def run_stages(self, run_id: str) -> list[dict[str, Any]]:
        """指定运行的阶段 checkpoint（stage 事件），按更新时间升序。"""
        with self._lock:
            rows = self.conn.execute(
                "SELECT stage, idempotency_key, status, updated_at "
                "FROM stage_checkpoints WHERE run_id=? ORDER BY updated_at ASC, rowid ASC",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]
