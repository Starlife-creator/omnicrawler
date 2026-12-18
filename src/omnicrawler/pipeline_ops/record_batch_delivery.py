"""A required inline-batch run cannot publish over the last good delivery until sealed."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Iterable
from typing import Any

from ..core.config import AppConfig
from ..core.run_state import COMPLETE_RUN_STATES, STATUS_ALIASES
from ..state import StateStore

_NOT_READY = "插件批次没有完整交付；已保留旧导出，已验收的记录仍可在本次运行中查看。"


class BatchDeliveryIncompleteError(ValueError):
    """The required batch checkpoint was saved unsealed; nothing was exported."""


BATCH_EXPORT_INCOMPLETE = (
    "该次补跑的输入已接收，但导出或收尾失败；不能作为完整交付或按坏输入再次补跑。"
    "请核对各项交付回执和实际文件，不要假定旧文件未变；需要重做时按原配置完整重跑。"
)


BATCH_RECOVERY_GUIDANCE = (
    "同一工作区共享请求队列，普通断点续跑和队列重试不适用于记录批次。"
    "修正输入后，使用原任务配置和原选中文件执行 omnicrawler run -c <原任务配置> 完整重跑；"
    "若为最近一次本地文件批次且成功来源未变，也可显式使用 --retry-batch-from <失败运行ID>。"
    "无法核对原记录或来源时必须完整重跑；已有记录和交付保留。"
)


def batch_needs_fresh_run(config: AppConfig, state: StateStore) -> bool:
    """Only a complete replacement clears an unsealed batch's shared queue custody."""
    if "plugin_batch" in config.section("extract"):
        return True
    # The frontier has no per-task ownership. Neither another task nor an
    # ordinary same-task run proves the partially consumed queue is safe.
    # A local file's request identity names its URI, never its file contents,
    # so correcting a file is allowed but omitting it cannot release the guard.
    return bool(state.rows("""
        WITH batches AS (
            SELECT r.rowid AS seq, r.status AS run_status, c.status AS seal,
                   CASE WHEN i.task_key GLOB 'id:*' THEN i.task_key ELSE 'path:' || r.config_path END AS owner,
                   json_extract(m.payload_json,'$.sha256') AS selection
            FROM stage_checkpoints c JOIN runs r ON r.run_id=c.run_id
            LEFT JOIN run_identities i ON i.run_id=r.run_id
            LEFT JOIN stage_checkpoints m ON m.run_id=r.run_id AND m.stage='plugin_batch_inputs'
                                        AND m.idempotency_key='selection' AND m.status='succeeded'
            WHERE c.stage='plugin_batch_delivery' AND c.idempotency_key='required'
        )
        SELECT 1 FROM batches bad WHERE bad.seal!='succeeded' AND NOT EXISTS (
            SELECT 1 FROM batches good WHERE good.seq>bad.seq AND good.owner=bad.owner
            AND good.run_status='succeeded' AND good.seal='succeeded'
            AND (bad.selection IS NULL OR good.selection=bad.selection)
        ) LIMIT 1
    """))


def require_partial_recovery_allowed(config: AppConfig, state: StateStore) -> None:
    if batch_needs_fresh_run(config, state):
        raise ValueError(BATCH_RECOVERY_GUIDANCE)


def batch_input_manifest(fingerprints: Iterable[str]) -> dict[str, int | str]:
    # No paths or input contents in the seal. Counts alone cannot distinguish
    # one selected input and one stale frontier input trading places.
    expected = sorted(set(fingerprints))
    return {"count": len(expected), "sha256": hashlib.sha256(json.dumps(expected).encode()).hexdigest()}


# Publication and an independent bundle reader must recognize the same source
# receipts. Keep refused/failed rows in the selection, not only the successes.
_PROJECTED_RECEIPTS = (
    "SELECT CASE WHEN c.stage='projected_records' AND c.status='succeeded' AND json_valid(c.payload_json) "
    "THEN json_extract(c.payload_json,'$.request_fingerprint') END AS fp, "
    "CASE WHEN json_valid(c.payload_json) THEN "
    "CASE WHEN json_type(c.payload_json,'$.record_ids')='array' AND "
    "json_array_length(c.payload_json,'$.record_ids')=("
    "SELECT COUNT(DISTINCT r.record_id) FROM json_each(c.payload_json,'$.record_ids') AS wanted "
    "JOIN records AS r ON wanted.type='text' AND r.record_id=wanted.value AND r.run_id=c.run_id "
    "AND r.request_fingerprint=json_extract(c.payload_json,'$.request_fingerprint')) "
    "THEN json_array_length(c.payload_json,'$.record_ids') END END AS records "
    "FROM stage_checkpoints AS c WHERE c.run_id=? AND c.stage IN ('plugin_batch_error','projected_records') "
    "AND (c.stage='plugin_batch_error' OR c.idempotency_key LIKE 'plugin-v1:%')"
)


def _projected_fingerprints(rows: Iterable[tuple[Any, Any]], maximum: int) -> set[str] | None:
    fingerprints: set[str] = set()
    for fingerprint, count in rows:
        if (not isinstance(fingerprint, str) or not fingerprint or fingerprint in fingerprints
                or type(count) is not int or count <= 0 or len(fingerprints) >= maximum):
            return None
        fingerprints.add(fingerprint)
    return fingerprints


def seal_batch_delivery(config: AppConfig, state: StateStore, run_id: str, status: str) -> None:
    if "plugin_batch" not in config.section("extract"):
        return
    stats = state.stats(run_id)
    receipts = state.rows(_PROJECTED_RECEIPTS, (run_id,))
    observed = {r["request_fingerprint"] for r in
                state.rows("SELECT DISTINCT request_fingerprint FROM responses WHERE run_id=?", (run_id,))}
    overlap = False
    if state.checkpoint(run_id, "plugin_batch_retry", "parent"):
        # Reuse is a separate observation type: never invent fetched responses.
        reused = {r["fp"] for r in state.rows(
            "SELECT idempotency_key AS fp FROM stage_checkpoints WHERE run_id=? AND stage='plugin_batch_reuse' "
            "AND status='succeeded'", (run_id,))}
        overlap = bool(reused & observed)
        observed |= reused
    selected = state.checkpoint(run_id, "plugin_batch_inputs", "selection") or {}
    expected = selected.get("payload")
    accepted = _projected_fingerprints(((row["fp"], row["records"]) for row in receipts), len(observed))
    complete = (selected.get("status") == "succeeded" and isinstance(expected, dict)
                and type(expected.get("count")) is int and not overlap
                and expected == batch_input_manifest(observed) and status == "succeeded" and not stats.get("errors")
                and bool(observed) and accepted == observed)
    counts: dict[str, int | str] = {"sources": len(observed), "accepted_sources": len(accepted or ())}
    if status == "cancelled":
        counts["reason"] = "cancelled"
    state.save_checkpoint(run_id, "plugin_batch_delivery", "required", counts,
                          status="succeeded" if complete else "failed")
    if not complete:
        raise BatchDeliveryIncompleteError(_NOT_READY)


_BATCH_CHECKPOINT = (
    "c.stage IN ('plugin_batch_delivery','plugin_batch_error','plugin_batch_inputs',"
    "'plugin_batch_retry','plugin_batch_reuse','projected_records') AND "
    "(c.stage!='projected_records' OR c.idempotency_key LIKE 'plugin-v1:%')"
)
_BATCH_ACTIVITY = f"SELECT 1 FROM stage_checkpoints c WHERE c.run_id=? AND ({_BATCH_CHECKPOINT}) LIMIT 1"


def _checked_seal(
    saved: dict[str, Any] | None, has_activity: Callable[[], bool],
) -> dict[str, Any] | None:
    """Return the seal or None for an ordinary run; an incomplete batch is neither."""
    if saved is None:
        if has_activity():
            raise ValueError(_NOT_READY)
        return None
    payload = saved["payload"]
    if saved["status"] != "succeeded":
        if isinstance(payload, dict) and payload.get("reason") == "retry_export_incomplete":
            raise ValueError(BATCH_EXPORT_INCOMPLETE)
        raise ValueError(_NOT_READY)
    if not isinstance(payload, dict):
        raise ValueError(_NOT_READY)
    return payload


def _snapshot_checkpoint(
    conn: sqlite3.Connection, run_id: str, stage: str, key: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT status,payload_json FROM stage_checkpoints WHERE run_id=? AND stage=? AND idempotency_key=?",
        (run_id, stage, key),
    ).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row[1])
    except (TypeError, ValueError, RecursionError):
        raise ValueError(_NOT_READY) from None
    if not isinstance(payload, dict):
        raise ValueError(_NOT_READY)
    return {"status": row[0], "payload": payload}


def require_bundle_seal(conn: sqlite3.Connection, run_id: str, run_status: str) -> None:
    """Use the bundle reader's snapshot. Never open or migrate a writable StateStore."""
    saved = _snapshot_checkpoint(conn, run_id, "plugin_batch_delivery", "required")
    payload = _checked_seal(saved, lambda: conn.execute(_BATCH_ACTIVITY, (run_id,)).fetchone() is not None)
    if payload is None:
        return
    # A new handoff, unlike an in-flight exporter, can check the final run and source receipts.
    selected = _snapshot_checkpoint(conn, run_id, "plugin_batch_inputs", "selection")
    if run_status != "succeeded" or not selected or selected["status"] != "succeeded":
        raise ValueError(_NOT_READY)
    expected = selected["payload"]
    sources, accepted = payload.get("sources"), payload.get("accepted_sources")
    if ("reason" in payload or type(sources) is not int or type(accepted) is not int
            or type(expected.get("count")) is not int or sources <= 0 or sources != accepted or sources != expected["count"]):
        raise ValueError(_NOT_READY)
    # Count alone is insufficient: a different source can replace a selected one.
    fingerprints = _projected_fingerprints(conn.execute(_PROJECTED_RECEIPTS, (run_id,)), accepted)
    if fingerprints is None or batch_input_manifest(fingerprints) != expected:
        raise ValueError(_NOT_READY)


def checked_batch_export(config: AppConfig, state: StateStore, run_id: str | None) -> str | None:
    required = "plugin_batch" in config.section("extract")
    explicit = run_id is not None
    if run_id is None:
        if required:
            run_id = (state.latest_run() or {}).get("run_id")
            if not run_id:
                raise ValueError(_NOT_READY)
        else:
            # Legacy cumulative export remains available after successful
            # batches. It must not ingest unsealed rows from any failed run.
            if state.rows(
                f"SELECT 1 FROM stage_checkpoints c WHERE ({_BATCH_CHECKPOINT}) AND NOT EXISTS ("
                "SELECT 1 FROM stage_checkpoints s WHERE s.run_id=c.run_id "
                "AND s.stage='plugin_batch_delivery' AND s.idempotency_key='required' AND s.status='succeeded') LIMIT 1"
            ):
                raise ValueError("记录批次任务含未封存运行；请指定运行 ID 后导出，避免汇总未完成结果")
            return None
    saved = state.checkpoint(run_id, "plugin_batch_delivery", "required")
    if _checked_seal(saved, lambda: bool(state.rows(_BATCH_ACTIVITY, (run_id,)))) is not None:
        return run_id
    if required:
        # An explicit historical selection can refer to a previously completed
        # ordinary run. New batch runs are tagged from their creation.
        target = state.rows("SELECT status FROM runs WHERE run_id=?", (run_id,)) if explicit else []
        status = str(target[0]["status"]).casefold() if target else ""
        if STATUS_ALIASES.get(status, status) not in COMPLETE_RUN_STATES:
            raise ValueError(_NOT_READY)
    return run_id
