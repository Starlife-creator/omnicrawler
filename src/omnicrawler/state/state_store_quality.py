"""StateStore 的「质量与审核」域 —— 从 state_store.py 抽出的 Mixin（P1-3 第二批）。

覆盖质量统计、审核队列、记录编辑与错误登记：
``add_quality_stats`` / ``quality_stats`` / ``review_queue`` / ``edit_record`` /
``add_error`` / ``stats``。

宿主共享方法（``_require_run_id`` / ``rows``）经 TYPE_CHECKING 声明。
"""
from __future__ import annotations

import heapq
import json
from typing import TYPE_CHECKING, Any

from ..core.extraction_diagnostic import NO_MATCH_REASONS
from ..core.models import CrawlRequest
from ..core.utils import json_text, utcnow

if TYPE_CHECKING:
    import sqlite3


class QualityMixin:
    """质量统计 / 审核队列域。"""

    # ---- 宿主契约 ----
    conn: sqlite3.Connection
    _lock: Any

    if TYPE_CHECKING:
        @staticmethod
        def _require_run_id(run_id: str | None) -> str | None: ...
        def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]: ...
    def add_quality_stats(self, run_id: str, field_stats: dict[str, dict[str, int]]) -> None:
        self._require_run_id(run_id)
        now = utcnow()
        rows = [
            (
                run_id,
                str(field_name),
                int(values.get("total", 0)),
                int(values.get("present", 0)),
                int(values.get("valid", 0)),
                int(values.get("anomalies", 0)),
                now,
            )
            for field_name, values in field_stats.items()
        ]
        if not rows:
            return
        with self._lock, self.conn:
            self.conn.executemany(
                """
                INSERT INTO quality_stats(run_id, field_name, total, present, valid, anomalies, updated_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(run_id, field_name) DO UPDATE SET
                    total=total+excluded.total,
                    present=present+excluded.present,
                    valid=valid+excluded.valid,
                    anomalies=anomalies+excluded.anomalies,
                    updated_at=excluded.updated_at
                """,
                rows,
            )

    def quality_stats(self, run_id: str) -> list[dict[str, Any]]:
        self._require_run_id(run_id)
        rows = self.rows(
            "SELECT field_name, total, present, valid, anomalies FROM quality_stats "
            "WHERE run_id=? ORDER BY field_name",
            (run_id,),
        )
        for row in rows:
            total = max(1, int(row["total"]))
            present = int(row["present"])
            row["completeness"] = round(present / total, 4)
            row["validation_pass_rate"] = round(int(row["valid"]) / max(1, present), 4)
        return rows

    def review_queue(
        self, run_id: str | None = None, *, limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return low-confidence records without requiring SQLite's optional JSON extension.

        FINAL-D6：`review_required` 判定下推为 evidence_json LIKE 谓词——
        此前全表拉取后逐行 json.loads 过滤，大库上 OOM 风险。LIKE 依赖
        json_text 的默认分隔符（`"review_required": true` 带空格）。
        `limit` 可选限制返回条数（None=全部，保持既有语义）。
        """
        self._require_run_id(run_id)
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise TypeError("limit must be an integer or None")
            if limit < 0:
                raise ValueError("limit cannot be negative")
            if limit == 0:
                return []
        clauses: list[str] = ['evidence_json LIKE \'%"review_required": true%\'']
        params: list[Any] = []
        if run_id:
            clauses.append("run_id=?")
            params.append(run_id)
        sql = (
            "SELECT record_id, run_id, source_url, data_json, evidence_json FROM records"
            + " WHERE "
            + " AND ".join(clauses)
        )
        queue: list[dict[str, Any]] = []
        ranked: list[tuple[int, int, dict[str, Any]]] = []
        position = 0
        batch_size = 256 if limit is None else max(64, min(1024, limit * 2))
        with self._lock:
            cursor = self.conn.execute(sql, params)
            while rows := cursor.fetchmany(batch_size):
                for row in rows:
                    evidence = json.loads(row["evidence_json"])
                    quality = evidence.get("_quality", {}) if isinstance(evidence, dict) else {}
                    if not quality.get("review_required"):
                        continue
                    resolution = evidence.get("_review", {}).get("resolution") if isinstance(evidence.get("_review"), dict) else None
                    if isinstance(resolution, dict) and resolution.get("decision") in {"confirmed", "ignored"}:
                        continue
                    priority = (3 if quality.get("dimensions", {}).get("conflicts") == "present" else
                                2 if quality.get("evidence_issues") or quality.get("validation_errors") or quality.get("missing_required") else 1)
                    item = {
                        "record_id": row["record_id"],
                        "run_id": row["run_id"],
                        "source_url": row["source_url"],
                        "data": json.loads(row["data_json"]),
                        "evidence": evidence,
                        "review_priority": priority,
                    }
                    position += 1
                    if limit is None:
                        queue.append(item)
                    else:
                        entry = (priority, -position, item)
                        if len(ranked) < limit:
                            heapq.heappush(ranked, entry)
                        elif entry[:2] > ranked[0][:2]:
                            heapq.heapreplace(ranked, entry)
        if limit is not None:
            return [item for _priority, _position, item in sorted(ranked, reverse=True)]
        return sorted(queue, key=lambda item: -item["review_priority"])

    def resolve_review(
        self, record_id: str, decision: str, *, actor: str = "local-user", reason: str = "manual review",
    ) -> dict[str, Any]:
        """Close one pending review_queue item without altering the raw data or quality evidence.

        ``confirmed`` acknowledges the missing/low-confidence observation; ``ignored`` dismisses
        it. The original ``_quality`` assessment stays immutable for audit; a resolution is
        recorded under ``_review.resolution`` and an audit event is appended. Later changes
        that need another review should create a new record/run instead of silently clearing it.
        """
        if decision not in {"confirmed", "ignored"}:
            raise ValueError("review decision must be confirmed or ignored")
        with self._lock, self.conn:
            row = self.conn.execute(
                "SELECT run_id, evidence_json FROM records WHERE record_id=?", (record_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown record: {record_id}")
            evidence = json.loads(row["evidence_json"])
            quality = evidence.get("_quality", {}) if isinstance(evidence, dict) else {}
            if not isinstance(quality, dict) or not quality.get("review_required"):
                raise ValueError("record is not pending review")
            created_at = utcnow()
            resolution = {
                "decision": decision, "actor": actor, "reason": reason, "created_at": created_at,
                "missing_required": list(quality.get("missing_required", [])),
            }
            evidence.setdefault("_review", {})["resolution"] = resolution
            self.conn.execute(
                "UPDATE records SET evidence_json=? WHERE record_id=?",
                (json_text(evidence), record_id),
            )
            count = self.conn.execute(
                "SELECT COUNT(*) AS n FROM audit_events WHERE action='review_queue_resolution' "
                "AND json_extract(details_json, '$.record_id')=?", (record_id,),
            ).fetchone()["n"]
            details = {"record_id": record_id, **resolution, "version": int(count) + 1}
            self.conn.execute(
                "INSERT INTO audit_events(run_id, action, actor, details_json, created_at) VALUES(?,?,?,?,?)",
                (row["run_id"], "review_queue_resolution", actor, json_text(details), created_at),
            )
        return resolution

    def edit_record(
        self,
        record_id: str,
        field_name: str,
        new_value: Any,
        *,
        actor: str = "local-user",
        reason: str = "manual review",
    ) -> None:
        """Apply a top-level field correction and append an immutable audit event."""
        if not field_name.strip():
            raise ValueError("field_name cannot be empty")
        with self._lock, self.conn:
            row = self.conn.execute(
                "SELECT data_json, evidence_json FROM records WHERE record_id=?",
                (record_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown record: {record_id}")
            data = json.loads(row["data_json"])
            evidence = json.loads(row["evidence_json"])
            old_value = data.get(field_name)
            data[field_name] = new_value
            edit = {
                "field": field_name,
                "old_value": old_value,
                "new_value": new_value,
                "actor": actor,
                "reason": reason,
                "created_at": utcnow(),
            }
            evidence.setdefault("_review", {}).setdefault("edits", []).append(edit)
            self.conn.execute(
                "UPDATE records SET data_json=?, evidence_json=? WHERE record_id=?",
                (json_text(data), json_text(evidence), record_id),
            )
            self.conn.execute(
                """
                INSERT INTO record_edits(
                    record_id, field_name, old_value_json, new_value_json, actor, reason, created_at
                ) VALUES(?,?,?,?,?,?,?)
                """,
                (
                    record_id,
                    field_name,
                    json_text(old_value),
                    json_text(new_value),
                    actor,
                    reason,
                    edit["created_at"],
                ),
            )

    def reassess_record(
        self, record_id: str, fields: dict[str, Any], *, threshold: float = 0.8,
        review_policy: str = "contract", review_low_confidence: bool = True,
        actor: str = "local-user", reason: str = "manual review",
    ) -> dict[str, Any]:
        """Re-run the field contract on the current data after a manual correction.

        The previous quality assessment is kept in evidence._review.reassessments;
        the new _quality is computed from the corrected data only. Any previous
        manual resolution is superseded (removed) because the corrected record
        needs a fresh decision if it still requires review. The data is not
        changed here - callers use edit_record / correct_record first.
        """
        from ..core.models import ExtractedRecord
        from ..quality.quality import assess_record

        if not isinstance(fields, dict) or not fields:
            raise ValueError("extract.fields cannot be empty for reassessment")
        with self._lock, self.conn:
            row = self.conn.execute(
                "SELECT run_id, source_url, record_type, data_json, evidence_json FROM records WHERE record_id=?",
                (record_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown record: {record_id}")
            data = json.loads(row["data_json"])
            evidence = json.loads(row["evidence_json"])
            from ..quality.semantic_changes import values_equal

            existing_review = evidence.get("_review")
            if isinstance(existing_review, dict):
                edited_fields = {
                    str(edit.get("field")) for edit in (existing_review.get("edits") or [])
                    if isinstance(edit, dict) and edit.get("field")
                }
                for field_name in edited_fields:
                    trace = evidence.get(field_name)
                    if (isinstance(trace, dict) and field_name in data
                            and not values_equal(trace.get("clean_value"), data.get(field_name))):
                        # The old extraction trace describes the pre-edit value. Move it
                        # aside instead of pretending the manual value is source evidence;
                        # the contract treats the field as unassessed (or still failing
                        # when it explicitly requires evidence).
                        existing_review.setdefault("stale_evidence", {})[field_name] = trace
                        evidence.pop(field_name, None)
            record = ExtractedRecord(row["source_url"], row["record_type"], data, evidence)
            quality = assess_record(
                record, fields, threshold, review_policy=review_policy,
                review_low_confidence=review_low_confidence,
            )
            created_at = utcnow()
            review = evidence.get("_review")
            if not isinstance(review, dict):
                review = {}
                evidence["_review"] = review
            review.setdefault("reassessments", []).append({
                "actor": actor, "reason": reason, "created_at": created_at,
                "previous_quality": review.get("quality_history", [])[-1]["quality"]
                if review.get("quality_history") else evidence.get("_quality"),
                "decision_superseded": review.pop("resolution", None),
            })
            review.setdefault("quality_history", []).append({
                "actor": actor, "reason": reason, "created_at": created_at, "quality": quality,
            })
            evidence["_quality"] = quality
            self.conn.execute(
                "UPDATE records SET evidence_json=? WHERE record_id=?",
                (json_text(evidence), record_id),
            )
            count = self.conn.execute(
                "SELECT COUNT(*) AS n FROM audit_events WHERE action='review_reassessment' "
                "AND json_extract(details_json, '$.record_id')=?", (record_id,),
            ).fetchone()["n"]
            self.conn.execute(
                "INSERT INTO audit_events(run_id, action, actor, details_json, created_at) VALUES(?,?,?,?,?)",
                (row["run_id"], "review_reassessment", actor,
                 json_text({"record_id": record_id, "review_required": bool(quality.get("review_required")),
                            "missing_required": list(quality.get("missing_required", [])),
                            "reason": reason, "version": int(count) + 1}), created_at),
            )
        return quality

    def correct_record(
        self, record_id: str, field_name: str, new_value: Any, fields: dict[str, Any], *,
        threshold: float = 0.8, review_policy: str = "contract", review_low_confidence: bool = True,
        actor: str = "local-user", reason: str = "manual review",
    ) -> dict[str, Any]:
        """Apply one top-level correction, then re-assess against the current field contract."""
        self.edit_record(record_id, field_name, new_value, actor=actor, reason=reason)
        return self.reassess_record(
            record_id, fields, threshold=threshold, review_policy=review_policy,
            review_low_confidence=review_low_confidence, actor=actor, reason=reason,
        )

    def add_error(self, run_id: str | None, request: CrawlRequest | None, stage: str, exc: Exception, retryable: bool = True) -> None:
        with self._lock, self.conn:
            self.conn.execute(
                "INSERT INTO errors(run_id, request_fingerprint, url, stage, error_type, message, retryable, created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    run_id, request.fingerprint if request else None, request.url if request else None,
                    stage, type(exc).__name__, str(exc)[:4000], int(retryable), utcnow(),
                ),
            )

    def error_messages(
        self, run_id: str | None = None, *, limit: int = 200
    ) -> list[str]:
        """本次运行登记过的错误文本（最近的在前），供 `diagnostics` 分类。

        ★ 2026-11-28：加这个方法是因为 `quality.diagnostics.diagnose_from_state()`
          调的是 `state_store.error_summary(run_id)` —— **StateStore 从来没有这个方法**。
          它被 try/except 包着，于是永远走 except 分支、永远返回 `[]`：

          ```
          >>> diagnose_from_state("run-1", StateStore(...))
          []          # 不是「没有错误」，是「方法不存在」
          ```

          「读不出」与「没有错误」长得一模一样 —— 正是本项目反复禁止的那类静默失败。

        返回的是**给诊断器吃的文本**：`"{stage}: {error_type}: {message}"`。
        把 stage 与 type 带上，`diagnose()` 的正则才有足够线索分类
        （例如只有 `TimeoutError` 而没有 `fetch:` 前缀时，规则可能匹配不到）。
        """
        bounded = max(1, min(int(limit), 1000))
        where, params = ("WHERE run_id=?", (run_id,)) if run_id else ("", ())
        rows = self.rows(
            "SELECT stage, error_type, message FROM errors "
            f"{where} ORDER BY id DESC LIMIT ?",
            (*params, bounded),
        )
        return [f"{row['stage']}: {row['error_type']}: {row['message']}" for row in rows]

    def stats(self, run_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            frontier = {row["status"]: row["n"] for row in self.conn.execute("SELECT status, COUNT(*) AS n FROM frontier GROUP BY status")}
            where, params = (" WHERE run_id=?", (run_id,)) if run_id else ("", ())
            responses = self.conn.execute(f"SELECT COUNT(*) AS n FROM responses{where}", params).fetchone()["n"]
            records = self.conn.execute(f"SELECT COUNT(*) AS n FROM records{where}", params).fetchone()["n"]
            errors = self.conn.execute(f"SELECT COUNT(*) AS n FROM errors{where}", params).fetchone()["n"]
            artifact_source = "run_artifacts" if run_id else "artifacts"
            artifacts = self.conn.execute(f"SELECT COUNT(*) AS n FROM {artifact_source}{where}", params).fetchone()["n"]
            semantic_changes = self.conn.execute(
                f"SELECT COUNT(*) AS n FROM semantic_changes{where}", params
            ).fetchone()["n"]
        result = {
            "frontier": frontier, "responses": responses, "records": records,
            "artifacts": artifacts, "errors": errors, "semantic_changes": semantic_changes,
        }
        if run_id:
            result["quality"] = self.quality_stats(run_id)
            counts = self.rows(
                "SELECT json_extract(payload_json, '$.reason') AS reason, COUNT(*) AS n "
                "FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' AND status='unverified' "
                "GROUP BY reason", (run_id,),
            )
            if counts:
                result["extraction_no_match"] = {
                    str(row["reason"]): row["n"] for row in counts if row["reason"] in NO_MATCH_REASONS
                }
        return result
