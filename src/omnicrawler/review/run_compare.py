from __future__ import annotations

import json
from typing import Any

from ..core.run_state import COMPLETE_RUN_STATES, STATUS_ALIASES
from ..quality.semantic_changes import compare_record_data, record_identity, same_record_data
from ..state import StateStore


def compare_runs(
    state: StateStore, before_run: str, after_run: str, *,
    provisional_collection_status: str | None = None,
) -> dict[str, Any]:
    """Compare durable runs, or verify live collection while delivery is still pending."""
    identity_rows = state.rows(
        "SELECT run_id, task_key FROM run_identities WHERE run_id IN (?,?)", (before_run, after_run),
    )
    task_keys = {row["run_id"]: row["task_key"] for row in identity_rows}
    if len(task_keys) != len({before_run, after_run}):
        raise ValueError("运行不存在或历史任务身份未映射，不能确认比较归属")
    if task_keys[before_run] != task_keys[after_run]:
        raise ValueError("不能比较不同任务的运行")
    before_settings = (state.checkpoint(before_run, "setup", "setup") or {}).get("payload", {}).get("semantic_settings", {})
    after_settings = (state.checkpoint(after_run, "setup", "setup") or {}).get("payload", {}).get("semantic_settings", {})
    before_missing = _has_unobserved_responses(state, before_run)
    before = _records(state, before_run, before_settings, before_missing)
    after_missing = _has_unobserved_responses(state, after_run)
    after = _records(state, after_run, after_settings, after_missing)
    ignored = set(after_settings["ignored_fields"]) if "ignored_fields" in after_settings else None
    keys = sorted(set(before) | set(after))
    run_rows = state.rows("SELECT run_id, status, summary_json FROM runs WHERE run_id IN (?,?)", (before_run, after_run))
    statuses = {row["run_id"]: row["status"] for row in run_rows}
    reasons = _deletion_reasons(state, before_run, after_run, run_rows, provisional_collection_status, after_missing)
    # A newly observed entity is not proof of an addition if the baseline was partial.
    baseline_reasons = _deletion_reasons(state, before_run, before_run, run_rows, None, before_missing)
    identity_changed = before_settings.get("identity_fields", []) != after_settings.get("identity_fields", [])
    if identity_changed:
        reasons.append("identity_contract_changed")
    context_changed = identity_changed or "scope_changed_or_unknown" in reasons
    after_complete = not reasons
    changes: list[dict[str, Any]] = []
    possible_removed = 0
    for key in keys:
        old = before.get(key)
        new = after.get(key)
        _, record_type, identity = json.loads(key)
        change = compare_record_data(old[0] if old else None, new[0] if new else None,
                                     identity=f"{record_type}|{identity}", ignored_fields=ignored)
        if change.change_type != "unchanged":
            item = change.to_dict()
            before_urls = sorted(old[1]) if old else []
            after_urls = sorted(new[1]) if new else []
            item.update(source_url=(after_urls or before_urls)[0],
                        before_source_urls=before_urls, after_source_urls=after_urls)
            if change.change_type == "added" and baseline_reasons:
                item["change_type"] = "first_seen"
                item["confirmed"] = False
            elif change.change_type == "removed" and not after_complete:
                item["change_type"] = "possibly_removed"
                item["confirmed"] = False
                possible_removed += 1
            else:
                item["confirmed"] = not context_changed
            changes.append(item)
    counts = {
        "added": sum(item["change_type"] == "added" for item in changes),
        "removed": sum(item["change_type"] == "removed" for item in changes),
        "modified": sum(item["change_type"] == "modified" for item in changes),
        "possibly_removed": possible_removed,
        "first_seen": sum(item["change_type"] == "first_seen" for item in changes),
    }
    return {
        "identity_confidence": "stable" if task_keys[before_run].startswith("id:") else "legacy_name_only",
        "before_run": before_run,
        "after_run": after_run,
        "after_run_status": statuses.get(after_run, "unknown"),
        "deletion_confirmation_reasons": reasons,
        "addition_baseline_reasons": baseline_reasons,
        **counts,
        "changes": changes,
        "notification_summary": {"total": len(changes), **counts, "requires_review": bool(possible_removed or counts["first_seen"]) or context_changed,
                                 "changed_fields": sorted({field for item in changes for field in item.get("modified_fields", [])})},
    }


def _has_unobserved_responses(state: StateStore, run_id: str) -> bool:
    return bool(state.rows(
        "SELECT 1 FROM responses r WHERE r.run_id=? AND NOT EXISTS "
        "(SELECT 1 FROM stage_checkpoints c WHERE c.run_id=r.run_id "
        "AND c.stage='record_observation' AND c.status='succeeded' AND c.idempotency_key=r.request_fingerprint) LIMIT 1",
        (run_id,),
    ))


def _records(
    state: StateStore, run_id: str, settings: dict[str, Any], missing_observations: bool,
) -> dict[str, tuple[dict[str, Any], set[str]]]:
    result: dict[str, tuple[dict[str, Any], set[str]]] = {}
    identity_fields = tuple(settings.get("identity_fields", ()))
    ignored = set(settings["ignored_fields"]) if "ignored_fields" in settings else None

    def collect(record: dict[str, Any]) -> None:
        data = record["data"]
        source = str(record["source_url"])
        identity = record_identity(data, source, identity_fields=identity_fields)
        key = json.dumps(["" if identity_fields else source, record["record_type"], identity], ensure_ascii=False)
        previous = result.get(key)
        if previous is None:
            result[key] = (data, {source})
        elif same_record_data(previous[0], data, ignored_fields=ignored):
            previous[1].add(source)
        else:
            raise ValueError("同轮业务身份存在冲突值；请复核，不能静默覆盖")

    # Reused pages keep their request snapshot, but do not create entity rows
    # when notifications are off. Even one changed page would otherwise mask
    # every unchanged page in the same run.
    snapshots = state.rows(
        "SELECT payload_json FROM stage_checkpoints "
        "WHERE run_id=? AND stage='record_observation' AND status='succeeded' ORDER BY updated_at, rowid", (run_id,),
    )
    if snapshots:
        for snapshot in snapshots:
            payload = json.loads(snapshot["payload_json"])
            records = payload.get("records") if isinstance(payload, dict) else None
            if not isinstance(records, list):
                raise ValueError("运行观测快照缺少有效的记录列表，不能可靠比较")
            for record in records:
                collect(record)
        if not missing_observations:
            return result  # An explicitly observed empty page is authoritative too.

    # Keep positive entity evidence in legacy or partially checkpointed runs.
    # Missing request coverage still prevents a confirmed removal below.
    observations = state.rows(
        "SELECT source_url, record_type, data_json FROM entity_observations WHERE run_id=? ORDER BY id", (run_id,),
    )
    for row in observations:
        collect({**row, "data": json.loads(row["data_json"])})
    if observations or snapshots:
        return result
    rows = state.rows(
        "SELECT source_url, record_type, data_json FROM records WHERE run_id=? ORDER BY record_id", (run_id,),
    )
    for row in rows:
        collect({**row, "data": json.loads(row["data_json"])})
    return result


def _deletion_reasons(
    state: StateStore, before_run: str, after_run: str, runs: list[dict[str, Any]],
    provisional_collection_status: str | None, missing_observations: bool,
) -> list[str]:
    after = next((row for row in runs if row["run_id"] == after_run), {})
    reasons: list[str] = []
    # 只有「完整成功」才敢把记录消失判成删除：旧词 `completed` 是 `succeeded` 的别名，
    # 这里按真源归一后再比，避免同一判据在别处又写成一份字面量集合。
    raw_status = str(provisional_collection_status if provisional_collection_status is not None else after.get("status") or "")
    if STATUS_ALIASES.get(raw_status.casefold(), raw_status.casefold()) not in COMPLETE_RUN_STATES:
        reasons.append("run_incomplete")
    # Frontier is workspace-wide. Read live state only while closing collection;
    # historical comparisons must use their own persisted coverage instead.
    summary = (
        state.stats(after_run) if provisional_collection_status is not None
        else json.loads(after.get("summary_json") or "{}")
    )
    delivery = (summary.get("export") or {}).get("delivery") or {}
    frontier = summary.get("frontier") or {}
    # Only a done request was covered. In-progress, blocked and unknown
    # queue states cannot prove that a missing record was actually removed.
    if delivery.get("budget_exhausted") or delivery.get("frontier_pending") or any(
        count for status, count in frontier.items() if status != "done"
    ):
        reasons.append("collection_incomplete")
    if summary.get("errors") or state.rows("SELECT 1 FROM errors WHERE run_id=? LIMIT 1", (after_run,)):
        reasons.append("collection_errors")
    before_setup = (state.checkpoint(before_run, "setup", "setup") or {}).get("payload", {})
    after_setup = (state.checkpoint(after_run, "setup", "setup") or {}).get("payload", {})
    if before_setup.get("comparison_scope") != after_setup.get("comparison_scope"):
        reasons.append("scope_changed_or_unknown")
    if after_setup.get("resume"):
        reasons.append("partial_resume")
    if after_setup and not after_setup.get("revisit_completed") and state.rows(
        "SELECT 1 FROM stage_checkpoints b WHERE b.run_id=? AND b.stage='record_observation' AND b.status='succeeded' "
        "AND NOT EXISTS (SELECT 1 FROM stage_checkpoints a WHERE a.run_id=? "
        "AND a.stage=b.stage AND a.status='succeeded' AND a.idempotency_key=b.idempotency_key) LIMIT 1",
        (before_run, after_run),
    ):
        reasons.append("previous_pages_not_revisited")
    if missing_observations:
        reasons.append("observations_unverified")
    if state.rows("SELECT 1 FROM responses WHERE run_id=? AND status_code=304 LIMIT 1", (after_run,)):
        # No response body means discovery coverage cannot be inferred from success alone.
        reasons.append("conditional_response_coverage_unverified")
    if after_setup and not state.rows(
        "SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' AND status='succeeded' LIMIT 1",
        (after_run,),
    ):
        reasons.append("no_observations")
    return reasons
