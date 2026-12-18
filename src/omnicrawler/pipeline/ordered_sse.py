"""Opt-in ordered publisher. Only a verified local export releases the next cursor."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

from ..core.models import CrawlRequest, ExtractedRecord, StreamRecordRequest
from ..core.record_storage_identity import storage_identity
from ..core.utils import json_text
from ..runtime.run_control import DeliveryClaim, RunControl
from .export_receipts import export_receipts_match
from .record_ingress import accept_stream_records

if TYPE_CHECKING:
    from ..core.config import AppConfig
    from ..state import StateStore

_STAGE = "ordered_sse_v1"
_STOP = "cooperative_stop"
_RETIRE = "stop_disposition"
_RETIRE_KIND = "confirmed-prepublication-stop-v1"


def _digest(value: object) -> str:
    return hashlib.sha256(json_text(value).encode()).hexdigest()


def _scope(config: AppConfig, comparison: str) -> str:
    return _digest(["id:" + config.section("project")["task_id"], comparison,
                    str(config.path), config.section("outputs")])


def check_existing_subscription(config: AppConfig, comparison: str | None = None) -> None:
    """Read the live WAL before StateStore is allowed to upgrade an existing database."""
    path = config.workspace / "state.sqlite3"
    if not path.exists():
        return
    try:
        from ..services.workspace_databases import stable_readonly_sqlite_uri

        with closing(sqlite3.connect(stable_readonly_sqlite_uri(path), uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("BEGIN")
            if comparison is None:
                if conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stage_checkpoints'"
                ).fetchone() and conn.execute(
                    "SELECT 1 FROM stage_checkpoints WHERE stage=? LIMIT 1", (_STAGE,),
                ).fetchone():
                    raise ValueError("此工作区已绑定受信 SSE，不能关闭事件身份后接管")
                return
            expected = _scope(config, comparison)
            if conn.execute("SELECT 1 FROM frontier LIMIT 1").fetchone():
                raise ValueError("受信 SSE 不接管历史队列")
            rows = conn.execute(
                "SELECT i.task_key,c.status,c.payload_json FROM runs r "
                "LEFT JOIN run_identities i ON i.run_id=r.run_id "
                "LEFT JOIN stage_checkpoints c ON c.run_id=r.run_id AND c.stage=? "
                "AND c.idempotency_key='subscription'", (_STAGE,),
            )
            for owner, status, payload in rows:
                if (owner != "id:" + config.section("project")["task_id"] or status != "succeeded"
                        or json.loads(payload) != {"scope": expected}):
                    raise ValueError("工作区缺少匹配的受信 SSE 订阅归属，请保留并另选工作区")
    except sqlite3.Error as exc:
        raise ValueError("旧工作区无法确认受信 SSE 订阅归属，拒绝迁移") from exc


class OrderedSse:
    """One dedicated workspace, one immutable subscription, consecutive IDs starting at 1."""

    def __init__(self, config: AppConfig, state: StateStore, scope: str, *, _settlement_view: bool = False):
        if _settlement_view and not state.conn.in_transaction:
            raise RuntimeError("ordered SSE settlement requires the locked state snapshot")
        self.state = state
        self._settlement_view = _settlement_view
        self.config = config
        self.comparison = scope
        self.owner = "id:" + config.section("project")["task_id"]
        self.scope = _scope(config, scope)
        self.cursor = 0
        self.previous = ""
        self.replayed = 0
        self.pending: dict[int, str] = {}
        self.retained_unpublished: dict[int, str] = {}
        self.verified: set[str] = set()
        self._load()

    def _rows(self, sql: str, params=()) -> list[dict]:
        if not self._settlement_view:
            return self.state.rows(sql, params)
        # These fixed product receipt lookups run only inside the exclusive
        # settlement transaction. They are not the generic audited SQL surface.
        if not self.state.conn.in_transaction:
            raise RuntimeError("ordered SSE settlement snapshot has ended")
        return [dict(row) for row in self.state.conn.execute(sql, params)]

    def bind(self, run_id: str) -> None:
        self.state.save_checkpoint(run_id, _STAGE, "subscription", {"scope": self.scope})

    def _load(self) -> None:
        # No migration or adoption of unowned records. Existing receipt slots
        # are keyed by the producer sequence, never by an output row number.
        if self._rows("SELECT 1 FROM frontier LIMIT 1"):
            raise ValueError("受信 SSE 需要独立工作区，不能接管既有队列")
        batches = self._rows(
            "SELECT r.run_id,i.task_key,c.payload_json,c.status,d.status AS disposed FROM runs r "
            "LEFT JOIN run_identities i ON i.run_id=r.run_id "
            "LEFT JOIN stage_checkpoints c ON c.run_id=r.run_id AND c.stage=? AND c.idempotency_key='cursor' "
            "LEFT JOIN stage_checkpoints d ON d.run_id=r.run_id AND d.stage=? AND d.idempotency_key=? "
            "WHERE c.run_id IS NOT NULL OR d.run_id IS NOT NULL "
            "OR EXISTS (SELECT 1 FROM records a WHERE a.run_id=r.run_id) "
            "ORDER BY r.rowid", (_STAGE, _STAGE, _RETIRE),
        )
        for row in batches:
            if row["task_key"] != self.owner or row["status"] != "succeeded":
                raise ValueError("受信 SSE 不能接管身份未知的历史记录")
            receipt = json.loads(row["payload_json"])
            end = receipt["cursor"]
            if (receipt["scope"] != self.scope or receipt["previous"] != self.previous
                    or receipt["start"] != self.cursor + 1 or type(end) is not int or end <= self.cursor):
                raise ValueError("受信 SSE 来源、订阅版本或游标链不匹配")
            if row["disposed"] is not None:
                expected = self._retirement_record(row["run_id"], receipt, live=False)
                recorded = self.state.checkpoint(row["run_id"], _STAGE, _RETIRE)
                if recorded is None or row["disposed"] != "succeeded" or recorded["payload"] != expected:
                    raise ValueError("ordered SSE unpublished disposition is not verified")
                for number in range(receipt["start"], end + 1):
                    event = self.state.checkpoint(row["run_id"], _STAGE, f"event:{number}")
                    if event is None:
                        raise ValueError("ordered SSE unpublished event receipt is missing")
                    digest = event["payload"]["frame_sha256"]
                    if self.retained_unpublished.setdefault(number, digest) != digest:
                        raise ValueError("ordered SSE unpublished attempts disagree on the received frame")
                continue
            for number in range(receipt["start"], end + 1):
                digest = self.retained_unpublished.pop(number, None)
                if digest is not None:
                    event = self.state.checkpoint(row["run_id"], _STAGE, f"event:{number}")
                    if not event or event["status"] != "succeeded" or event["payload"]["frame_sha256"] != digest:
                        raise ValueError("ordered SSE delivered frame disagrees with retained observation")
            self.previous = row["run_id"]
            self.cursor = end
        if self.previous:
            self._verify_batch(self.previous)

    def _verify_batch(self, run_id: str) -> None:
        if run_id in self.verified:
            return
        cursor = self.state.checkpoint(run_id, _STAGE, "cursor")
        if (not cursor or cursor["status"] != "succeeded" or cursor["payload"]["scope"] != self.scope
                or cursor["payload"]["delivery_key"] != run_id + ":export:default"):
            raise ValueError("缺少受信 SSE 批次回执")
        start = cursor["payload"]["start"]
        end = cursor["payload"]["cursor"]
        records = self._rows(
            "SELECT record_id, data_json, request_fingerprint, source_url,record_type FROM records WHERE run_id=?",
            (run_id,),
        )
        by_id = {row["record_id"]: row for row in records}
        if len(records) != end - start + 1:
            raise ValueError("受信 SSE 批次记录数不符")
        for number in range(start, end + 1):
            proof = self.state.checkpoint(run_id, _STAGE, f"event:{number}")
            if not proof or proof["status"] != "succeeded":
                raise ValueError("缺少受信 SSE 事件回执")
            event = proof["payload"]
            if (event["scope"] != self.scope or event["id"] != number or len(event["records"]) != 1
                    or event["event_number"] != number - start + 1):
                raise ValueError("受信 SSE 事件归属不符")
            saved = event["records"][0]
            row = by_id.pop(saved["record_id"], None)
            if (not row or row["request_fingerprint"] != event["request"]
                    or row["source_url"] != self.config.section("source")["seeds"][0]
                    or _digest(json.loads(row["data_json"])) != saved["sha256"]):
                raise ValueError("受信 SSE 记录被替换或缺失")
            data = json.loads(row["data_json"])
            request = StreamRecordRequest(row["source_url"], _fingerprint_pin=event["request"],
                                          event_number=event["event_number"])
            record = ExtractedRecord(row["source_url"], row["record_type"], data)
            if (storage_identity(run_id, request, record, 1)[0] != saved["record_id"]
                    or _digest({"id": str(number), **data}) != event["frame_sha256"]
                    or saved["fields"] != {key: _digest(value) for key, value in data.items()}):
                raise ValueError("受信 SSE 原帧、字段或发生坐标不匹配")
        self.verified.add(run_id)

    def require_unissued(self, run_id: str | None) -> DeliveryClaim:
        if not run_id or run_id != self.previous:
            raise ValueError("只允许显式核对最新受信 SSE 接收批次")
        if self.state.export_commit(run_id + ":export:default") is not None:
            raise ValueError("已存在交付尝试，请按原回执对账，禁止重复交付")
        if self.state.interrupted_run_owner(run_id) is not True:
            raise ValueError("仅允许恢复最新的中断运行，不能发布已取消或终止的批次")
        cursor = self.state.checkpoint(run_id, _STAGE, "cursor")
        if not cursor:
            raise ValueError("缺少受信 SSE 游标")
        return DeliveryClaim(self.config.workspace / "run_control.json", cursor["payload"]["generation"])

    def _delivery_pin(self, run_id: str, *, live: bool) -> str:
        key = run_id + ":export:default"
        export = self.state.export_commit(key)
        proof = self.state.checkpoint(run_id, "export_input", key)
        if (not export or export["status"] != "succeeded" or export["run_id"] != run_id
                or export["exporter"] != "default" or not proof or proof["status"] != "succeeded"
                or (live and not export_receipts_match(
                    self.config.workspace, export["result"], proof["payload"].get("output_receipts"),
                    verify_csv=True, verify_jsonl=True,
                ))):
            raise ValueError(f"ordered SSE delivery custody is unverified for {run_id}")
        return _digest([export["result"], proof["payload"]])

    def require_delivery(self) -> None:
        if self.previous:
            self._delivery_pin(self.previous, live=True)

    def note_cooperative_stop(self, run_id: str, generation: str) -> bool:
        """Record only an observed same-generation stop before invoking the exporter."""
        cursor = self.state.checkpoint(run_id, _STAGE, "cursor")
        if not cursor:
            return False
        if (cursor["status"] != "succeeded" or cursor["payload"]["generation"] != generation
                or cursor["payload"]["scope"] != self.scope
                or not _positive_stop(self.config, generation) or self._has_export_attempt(run_id)):
            return False
        self.state.save_checkpoint(run_id, _STAGE, _STOP, self._stopped_observation(run_id, cursor["payload"]))
        return True

    def _has_export_attempt(self, run_id: str) -> bool:
        return bool(self._rows(
            "SELECT 1 FROM export_commits WHERE run_id=? UNION ALL "
            "SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage='export_input' LIMIT 1",
            (run_id, run_id),
        ))

    def _stopped_observation(self, run_id: str, cursor: dict) -> dict:
        self._verify_batch(run_id)
        frames = hashlib.sha256()
        for number in range(cursor["start"], cursor["cursor"] + 1):
            event = self.state.checkpoint(run_id, _STAGE, f"event:{number}")
            if event is None:
                raise ValueError("ordered SSE stopped frame receipt is missing")
            frame = event["payload"]
            if event["status"] != "succeeded" or frame["id"] != number:
                raise ValueError("ordered SSE stopped frame receipt is missing")
            frames.update(json_text([number, frame["frame_sha256"], frame["records"][0]["record_id"]]).encode())
            frames.update(b"\n")
        return {"scope": self.scope, "generation": cursor["generation"], "cursor_sha256": _digest(cursor),
                "frames_sha256": frames.hexdigest()}

    def _retirement_record(self, run_id: str, cursor: dict, *, live: bool) -> dict:
        rows = self._rows("SELECT status,finished_at,summary_json FROM runs WHERE run_id=?", (run_id,))
        source = self.state.checkpoint(run_id, _STAGE, "subscription")
        stop = self.state.checkpoint(run_id, _STAGE, _STOP)
        generation = cursor["generation"]
        if (len(rows) != 1 or rows[0]["status"] != "cancelled" or not rows[0]["finished_at"]
                or not source or source["status"] != "succeeded" or source["payload"] != {"scope": self.scope}
                or not stop or stop["status"] != "succeeded"
                or self._has_export_attempt(run_id)
                or (live and not _positive_stop(self.config, generation))):
            raise ValueError("ordered SSE stop cannot be proved to precede all delivery attempts")
        summary = json.loads(rows[0]["summary_json"])
        if (summary.get("run_id") != run_id or summary.get("status") != "cancelled"
                or summary.get("export", {}).get("delivery_outcome")
                != {"status": "not_published", "reason": "cancelled"}):
            raise ValueError("ordered SSE stopped run has no exact no-publication outcome")
        observation = self._stopped_observation(run_id, cursor)
        if stop["payload"] != observation:
            raise ValueError("ordered SSE received frame evidence changed after stop")
        previous = cursor["previous"]
        previous_cursor = cursor["start"] - 1
        if previous:
            prior = self.state.checkpoint(previous, _STAGE, "cursor")
            if (not prior or prior["status"] != "succeeded" or prior["payload"]["cursor"] != previous_cursor
                    or prior["payload"]["scope"] != self.scope
                    or self.state.checkpoint(previous, _STAGE, _RETIRE) is not None):
                raise ValueError("ordered SSE preceding delivered head does not match the stopped run")
            self._verify_batch(previous)
            prior_delivery = self._delivery_pin(previous, live=live)
        else:
            if previous_cursor != 0 or (live and self._rows("SELECT 1 FROM export_commits LIMIT 1")):
                raise ValueError("ordered SSE initial stopped run is not an empty delivery history")
            prior_delivery = None
        return {
            "kind": _RETIRE_KIND, "run_id": run_id, **observation, "previous": previous,
            "previous_cursor": previous_cursor, "previous_delivery_sha256": prior_delivery,
        }

    def settle_cooperative_stop(self, run_id: str) -> dict:
        """Retire one explicitly requested stopped tail, retaining all input evidence."""
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("ordered SSE disposition requires one exact run ID")
        if not self._settlement_view or not self.state.conn.in_transaction:
            raise RuntimeError("ordered SSE stop requires an explicit locked settlement")
        tail = self._rows("SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1")
        cursor = self.state.checkpoint(run_id, _STAGE, "cursor")
        if not tail or tail[0]["run_id"] != run_id or not cursor or cursor["status"] != "succeeded":
            raise ValueError("ordered SSE disposition requires the exact latest stopped attempt")
        prior = self.state.checkpoint(run_id, _STAGE, _RETIRE)
        if prior is None and self.previous != run_id:
            raise ValueError("ordered SSE stopped attempt is not the owned input head")
        result = self._retirement_record(run_id, cursor["payload"], live=True)
        if not _positive_stop(self.config, result["generation"]):
            raise ValueError("ordered SSE stop changed while rechecking custody")
        if prior is not None:
            if prior["status"] != "succeeded" or prior["payload"] != result:
                raise ValueError("ordered SSE stop already has a different disposition")
        else:
            self.state.save_checkpoint(run_id, _STAGE, _RETIRE, result)
        return {"status": "not_published", "disposition": "retained_for_replay",
                "run_id": run_id, "cursor": result["previous_cursor"]}

    def observe(self, item: ExtractedRecord) -> bool:
        raw = item.data.get("id")
        if (not isinstance(raw, str) or not re.fullmatch(r"[1-9][0-9]{0,18}", raw)
                or int(raw) >= 2**63 or "data" not in item.data):
            raise ValueError("受信 SSE 事件缺少明确的正整数 id 或 data")
        number = int(raw)
        digest = _digest(item.data)
        if number <= self.cursor:
            rows = self._rows(
                "SELECT e.run_id,e.payload_json FROM stage_checkpoints e "
                "WHERE e.stage=? AND e.idempotency_key=? AND e.status='succeeded' AND NOT EXISTS("
                "SELECT 1 FROM stage_checkpoints d WHERE d.run_id=e.run_id AND d.stage=? AND d.idempotency_key=?)",
                (_STAGE, f"event:{number}", _STAGE, _RETIRE),
            )
            if len(rows) != 1:
                raise ValueError("受信 SSE 历史发生回执缺失或重复")
            old = json.loads(rows[0]["payload_json"])
            self._verify_batch(rows[0]["run_id"])
            if old["scope"] != self.scope or old["id"] != number:
                raise ValueError("受信 SSE 发生归属不符")
            prior = old["frame_sha256"]
        else:
            retired = self.retained_unpublished.get(number)
            if retired is not None and retired != digest:
                raise ValueError("ordered SSE replay differs from the retained unpublished frame")
            prior = self.pending.get(number)
        if prior is not None:
            if prior != digest:
                raise ValueError("同一 SSE 事件 ID 内容冲突，本批未接收")
            self.replayed += 1
            return False
        if number != self.cursor + len(self.pending) + 1:
            raise ValueError("受信 SSE 事件序列存在缺口")
        self.pending[number] = digest
        # The publisher identity belongs to the occurrence, not the business value.
        item.data = {key: value for key, value in item.data.items() if key != "id"}
        return True

    def commit(self, run_id: str, request: CrawlRequest, batches: list[list[ExtractedRecord]], generation: str) -> int:
        if not self.pending:
            return 0
        if len(self.pending) != len(batches) or any(len(rows) != 1 for rows in batches):
            raise ValueError("受信 SSE 事件没有可核对的记录")
        saved = 0
        with self.state.record_stage_transaction():
            head = OrderedSse(self.config, self.state, self.comparison)
            if (head.cursor, head.previous) != (self.cursor, self.previous):
                raise ValueError("受信 SSE 发生并发变更，请重新读取")
            for (number, digest), records in zip(self.pending.items(), batches, strict=True):
                if ("id" in records[0].data or _digest({"id": str(number), **records[0].data}) != digest):
                    raise ValueError("受信 SSE 仅支持完整原帧，不能丢弃或改写字段")
                count, event = accept_stream_records(self.state, run_id, request, records)
                if count != len(records):
                    raise ValueError("受信 SSE 记录未完整接收")
                saved += count
                self.state.save_checkpoint(run_id, _STAGE, f"event:{number}", {
                    "scope": self.scope, "id": number, "frame_sha256": digest,
                    "request": request.fingerprint, "event_number": event.event_number,
                    "records": [{
                        "record_id": storage_identity(run_id, event, record, i)[0],
                        "sha256": _digest(record.data),
                        "fields": {k: _digest(v) for k, v in record.data.items()},
                    } for i, record in enumerate(records, 1)],
                })
            end = self.cursor + len(self.pending)
            self.state.save_checkpoint(run_id, _STAGE, "cursor", {
                "scope": self.scope, "previous": self.previous, "start": self.cursor + 1,
                "cursor": end, "delivery_key": run_id + ":export:default", "generation": generation,
            })
        self.cursor = end
        return saved


def _positive_stop(config: AppConfig, generation: str) -> bool:
    if not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation):
        return False
    from ..services.verified_delivery import _clean_path

    control = RunControl(config.workspace)
    try:
        if _clean_path(control.path).st_size > 4096:
            return False
        current = control.read()
    except (OSError, ValueError, RuntimeError, RecursionError):
        return False
    return current.get("stop_requested") is True and current.get("generation") == generation


def settle_existing_cooperative_stop(config: AppConfig, run_id: str) -> dict:
    """No pipeline startup, source contact, export, or run-control mutation."""
    from ..core.comparison_scope import _comparison_scope
    from ..core.native_sse_policy import native_sse_response_policy
    from ..fetching.session_lease import session_lease
    from ..services.verified_delivery import _db_stamp
    from ..state import StateStore

    policy = native_sse_response_policy(config)
    if policy is None or policy.identity is None or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise ValueError("ordered SSE stop settlement requires opt-in and one exact run ID")
    database = config.workspace / "state.sqlite3"
    _db_stamp(database)  # No lock file should be created for a nonexistent state.
    comparison = _comparison_scope(config)
    with session_lease(config.workspace):
        check_existing_subscription(config, comparison)
        info, _ = _db_stamp(database)
        with StateStore.open_existing_for_claim(database, info) as state, state.record_stage_transaction():
            return OrderedSse(config, state, comparison, _settlement_view=True).settle_cooperative_stop(run_id)


def require_nonordered_row_delivery(conn: sqlite3.Connection, run_id: str) -> None:
    """A row-reading delivery service may not mint alternate ordered SSE artifacts."""
    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stage_checkpoints'"
    ).fetchone() and conn.execute(
        "SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage=? LIMIT 1", (run_id, _STAGE),
    ).fetchone():
        raise ValueError("ordered SSE uses only its original custody-checked delivery")


def require_ordered_export_candidate(state: StateStore, run_id: str | None) -> None:
    """The ordered built-in writer is always scoped to an exact unretired input attempt."""
    if not run_id or state.checkpoint(run_id, _STAGE, _RETIRE) is not None:
        raise ValueError("ordered SSE unpublished evidence cannot be exported")
    incoming = state.checkpoint(run_id, _STAGE, "cursor")
    subscription = state.checkpoint(run_id, _STAGE, "subscription")
    owner = state.rows("SELECT status FROM runs WHERE run_id=?", (run_id,))
    if (not incoming or incoming["status"] != "succeeded" or not subscription
            or subscription["status"] != "succeeded" or subscription["payload"] != {
                "scope": incoming["payload"]["scope"],
            } or len(owner) != 1 or owner[0]["status"] != "running"):
        raise ValueError("ordered SSE built-in delivery requires the exact active candidate")


def nonretired_record_count(state: StateStore) -> int:
    return state.rows(
        "SELECT count(*) AS n FROM records r WHERE NOT EXISTS("
        "SELECT 1 FROM stage_checkpoints d WHERE d.run_id=r.run_id AND d.stage=? AND d.idempotency_key=?)",
        (_STAGE, _RETIRE),
    )[0]["n"]
