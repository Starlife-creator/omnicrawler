"""A required inline-batch run cannot publish over the last good delivery until sealed."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable

from ..core.config import AppConfig
from ..core.run_state import COMPLETE_RUN_STATES, STATUS_ALIASES
from ..state import StateStore

_NOT_READY = "插件批次没有完整交付；已保留旧导出，已验收的记录仍可在本次运行中查看。"


def batch_input_manifest(fingerprints: Iterable[str]) -> dict[str, int | str]:
    # No paths or input contents in the seal. Counts alone cannot distinguish
    # one selected input and one stale frontier input trading places.
    expected = sorted(set(fingerprints))
    return {"count": len(expected), "sha256": hashlib.sha256(json.dumps(expected).encode()).hexdigest()}


def seal_batch_delivery(config: AppConfig, state: StateStore, run_id: str, status: str) -> None:
    if "plugin_batch" not in config.section("extract"):
        return
    stats = state.stats(run_id)
    receipts = state.rows(
        "SELECT json_extract(payload_json,'$.request_fingerprint') AS fp, "
        "json_array_length(payload_json,'$.record_ids') AS records FROM stage_checkpoints "
        "WHERE run_id=? AND stage='projected_records' AND idempotency_key LIKE 'plugin-v1:%' AND status='succeeded'",
        (run_id,),
    )
    observed = {r["request_fingerprint"] for r in
                state.rows("SELECT DISTINCT request_fingerprint FROM responses WHERE run_id=?", (run_id,))}
    expected = (state.checkpoint(run_id, "plugin_batch_inputs", "selection") or {}).get("payload")
    complete = (expected == batch_input_manifest(observed) and status == "succeeded" and not stats.get("errors") and bool(observed)
                and {r["fp"] for r in receipts} == observed and all(r["records"] for r in receipts))
    state.save_checkpoint(run_id, "plugin_batch_delivery", "required",
                          {"sources": len(observed), "accepted_sources": len(receipts)},
                          status="succeeded" if complete else "failed")
    if not complete:
        raise ValueError(_NOT_READY)


def checked_batch_export(config: AppConfig, state: StateStore, run_id: str | None) -> str | None:
    required = "plugin_batch" in config.section("extract")
    explicit = run_id is not None
    batch_checkpoint = (
        "(c.stage='plugin_batch_delivery' AND c.idempotency_key='required') OR c.stage='plugin_batch_error' OR "
        "(c.stage='projected_records' AND c.idempotency_key LIKE 'plugin-v1:%')"
    )
    if run_id is None:
        if required:
            run_id = (state.latest_run() or {}).get("run_id")
            if not run_id:
                raise ValueError(_NOT_READY)
        else:
            # Legacy cumulative export remains available after successful
            # batches. It must not ingest unsealed rows from any failed run.
            if state.rows(
                f"SELECT 1 FROM stage_checkpoints c WHERE ({batch_checkpoint}) AND NOT EXISTS ("
                "SELECT 1 FROM stage_checkpoints s WHERE s.run_id=c.run_id "
                "AND s.stage='plugin_batch_delivery' AND s.idempotency_key='required' AND s.status='succeeded') LIMIT 1"
            ):
                raise ValueError("记录批次任务含未封存运行；请指定运行 ID 后导出，避免汇总未完成结果")
            return None
    saved = state.checkpoint(run_id, "plugin_batch_delivery", "required")
    if saved is not None:
        if saved["status"] != "succeeded":
            raise ValueError(_NOT_READY)
        return run_id
    if state.rows(f"SELECT 1 FROM stage_checkpoints c WHERE c.run_id=? AND ({batch_checkpoint}) LIMIT 1", (run_id,)):
        raise ValueError(_NOT_READY)
    if required:
        # An explicit historical selection can refer to a previously completed
        # ordinary run. New batch runs are tagged from their creation.
        target = state.rows("SELECT status FROM runs WHERE run_id=?", (run_id,)) if explicit else []
        status = str(target[0]["status"]).casefold() if target else ""
        if STATUS_ALIASES.get(status, status) not in COMPLETE_RUN_STATES:
            raise ValueError(_NOT_READY)
    return run_id
