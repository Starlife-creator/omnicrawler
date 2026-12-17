from __future__ import annotations

import json
from typing import Any

from ..core.plugin_record_batch import IDENTITY_FIELD
from ..core.run_state import COMPLETE_RUN_STATES, STATUS_ALIASES
from ..quality.semantic_changes import (
    ObservedFieldChange,
    _ignored_names,
    classify_observed_fields,
    compare_record_data,
    record_identity,
    same_record_data,
)
from ..state import StateStore
from ..state.field_observations import FieldHistory, observation_scope, stable_pair


def compare_runs(
    state: StateStore, before_run: str, after_run: str, *,
    provisional_collection_status: str | None = None, field_times: bool = False,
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
    before_setup = state.checkpoint(before_run, "setup", "setup") or {}
    after_setup = state.checkpoint(after_run, "setup", "setup") or {}
    before_settings = before_setup.get("payload", {}).get("semantic_settings", {})
    after_settings = after_setup.get("payload", {}).get("semantic_settings", {})
    before_missing = _has_unobserved_responses(state, before_run)
    before_projected = _projected_records(state, before_run)
    before = _records(state, before_run, before_settings, before_missing, before_projected)
    after_missing = _has_unobserved_responses(state, after_run)
    after_projected = _projected_records(state, after_run)
    after = _records(state, after_run, after_settings, after_missing, after_projected)
    legacy_pdf = not before_projected and bool(
        ((state.checkpoint(before_run, "pdf", "pdf") or {}).get("payload") or {}).get("main_records")
    )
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
    observation_reason = "observation_only_coverage"
    observation_only = observation_reason in reasons or observation_reason in baseline_reasons
    observation_change_unverified = observation_only and bool(
        (set(reasons) | set(baseline_reasons)) - {observation_reason}
    )
    changes: list[dict[str, Any]] = []
    columns: list[dict[str, Any]] = []
    identity_fields = tuple(after_settings.get("identity_fields", ()))
    task = task_keys[after_run]
    scope = observation_scope(task, after_setup.get("payload", {}), identity_fields)
    history = None
    if (scope and not context_changed and before_setup.get("status") == after_setup.get("status") == "succeeded"
            and observation_scope(task, before_setup.get("payload", {}), identity_fields) == scope):
        history = FieldHistory(state.conn, task, scope, identity_fields, after_run, state.path.parent)
    clocks: list[dict[str, Any]] = []
    clock_sources: dict[str, list[tuple[str, str, dict[str, Any], dict[str, Any], dict[str, Any]]]] = {}
    possible_removed = 0
    for key in keys:
        old = before.get(key)
        new = after.get(key)
        key_parts = json.loads(key)
        _, record_type, identity = key_parts[:3]
        projected = len(key_parts) == 4
        legacy_projected = (
            legacy_pdf and old is not None
            and record_type in {"pdf_page", "pdf_document"}
            and isinstance(old[0].get("pdf_record_key"), str)
        )
        change = compare_record_data(old[0] if old else None, new[0] if new else None,
                                     identity=f"{record_type}|{identity}", ignored_fields=ignored)
        if (history is not None and not projected and not legacy_projected and old and new
                and (change.added_fields or change.removed_fields) and old[1] == new[1] and len(old[1]) == 1
                and next(iter(old[1])).strip() and stable_pair(old[0], new[0], identity_fields)):
            source = next(iter(old[1]))
            with state._lock:
                earlier = history.earlier(
                    before_run, source, record_type, identity, old[0], change.added_fields, completed_row=new[0],
                )
            change = classify_observed_fields(change, earlier_values=earlier)
            if isinstance(change, ObservedFieldChange):
                columns.append({"identity": change.identity, "unobserved_fields": change.unobserved_fields,
                                "observed_again_after_gap": change.observed_again_after_gap,
                                "unknown_fields": change.unknown_fields})
        if field_times and history is not None and old and new and not projected and not legacy_projected:
            entry: dict[str, Any] = {"identity": change.identity, "status": "unknown", "fields": {}}
            clocks.append(entry)
            if (old[1] == new[1] and len(old[1]) == 1 and next(iter(old[1])).strip()
                    and stable_pair(old[0], new[0], identity_fields)):
                clock_sources.setdefault(next(iter(old[1])), []).append((record_type, identity, old[0], new[0], entry))
        if change.change_type != "unchanged":
            item = change.to_dict()
            before_urls = sorted(old[1]) if old else []
            after_urls = sorted(new[1]) if new else []
            item.update(source_url=(after_urls or before_urls)[0],
                        before_source_urls=before_urls, after_source_urls=after_urls)
            if change.change_type == "added" and (baseline_reasons or (projected and not before_projected)):
                item["change_type"] = "first_seen"
                item["confirmed"] = False
            elif change.change_type == "removed" and (not after_complete or projected or legacy_projected):
                item["change_type"] = "possibly_removed"
                item["confirmed"] = False
                if projected or legacy_projected:
                    item["confirmation_reason"] = "projected_source_coverage_unverified"
                possible_removed += 1
            else:
                item["confirmed"] = not context_changed and not observation_change_unverified
                if change.change_type == "modified" and observation_change_unverified:
                    item["confirmation_reason"] = "observation_comparison_unverified"
            changes.append(item)
    if field_times and history is not None:
        hidden = _ignored_names(ignored)
        # One bounded page walk per source, including when there are no semantic changes.
        for url, pairs in clock_sources.items():
            with state._lock:
                pages = history.clock_pages(before_run, url)
                for kind, entity, prior, latest, entry in pairs:
                    times = history.field_times(pages, before_run, url, kind, entity, prior, latest, hidden)
                    if times:
                        entry.update(status="verified", fields=times)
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
        **({"field_observations": columns} if columns else {}),
        **({"field_times": clocks} if field_times else {}),
        "notification_summary": {"total": len(changes), **counts,
                                 "requires_review": (any(not item["confirmed"] for item in changes) or context_changed
                                                     or any(row["unknown_fields"] for row in columns)),
                                 "changed_fields": sorted({field for item in changes for field in item.get("modified_fields", [])})},
    }


def _has_unobserved_responses(state: StateStore, run_id: str) -> bool:
    return bool(state.rows(
        "SELECT 1 FROM responses r WHERE r.run_id=? AND NOT EXISTS "
        "(SELECT 1 FROM stage_checkpoints c WHERE c.run_id=r.run_id "
        "AND c.stage='record_observation' AND c.status='succeeded' AND c.idempotency_key=r.request_fingerprint) LIMIT 1",
        (run_id,),
    ))



def _projected_records(state: StateStore, run_id: str) -> dict[str, dict[str, Any]]:
    # A response observation cannot describe a post-collection projection.
    # Only include rows identified by host admission, not by a data field
    # an ordinary extractor could happen to emit with the same name.
    rows = state.rows(
        "SELECT DISTINCT r.record_id, r.source_url, r.record_type, r.data_json, "
        "json_extract(c.payload_json,'$.identity_field') AS identity_field "
        "FROM stage_checkpoints c JOIN json_each(c.payload_json, '$.record_ids') j "
        "JOIN records r ON r.record_id=j.value AND r.run_id=c.run_id "
        "WHERE c.run_id=? AND c.stage='projected_records' AND c.status='succeeded' "
        "AND j.type='text' ORDER BY r.record_id",
        (run_id,),
    )
    return {row["record_id"]: row for row in rows}


def _records(
    state: StateStore, run_id: str, settings: dict[str, Any], missing_observations: bool,
    projected: dict[str, dict[str, Any]],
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

    for row in projected.values():
        data = json.loads(row["data_json"])
        source = row["source_url"]
        # Keys are scoped to verified PDF inputs. Web business identity
        # fields (such as SKU) neither merge pages nor change their identity.
        field = row.get("identity_field") or "pdf_record_key"
        if field not in {"pdf_record_key", IDENTITY_FIELD}:
            raise ValueError("Unsupported record projection identity contract")
        identity = data[field]
        key = json.dumps([source, row["record_type"], identity, "projection"], ensure_ascii=False)
        result[key] = (data, {source})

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
        "SELECT record_id, source_url, record_type, data_json FROM records WHERE run_id=? ORDER BY record_id", (run_id,),
    )
    for row in rows:
        if row["record_id"] not in projected:
            collect({**row, "data": json.loads(row["data_json"])})
    return result


def _pagination_evidence_gaps(state: StateStore, run_id: str) -> list[str]:
    """A drained workspace queue is not proof that this run reached its declared next page.

    Older steps lacked a target fingerprint. Only a single discovered edge identifies it
    unambiguously; an explicit invalid target is not a legacy omission.
    Missing identity evidence is not a known but unobserved page.
    """
    row, = state.rows(
        """
        WITH declared AS (
            SELECT substr(idempotency_key,6) AS parent,
                   CASE WHEN json_valid(payload_json)
                        THEN json_type(payload_json,'$.next_request_sha256') END AS target_type,
                   CASE WHEN json_valid(payload_json)
                        THEN json_extract(payload_json,'$.next_request_sha256') END AS target,
                   CASE WHEN json_valid(payload_json) THEN json_type(payload_json,'$.discovered')='integer'
                        AND json_extract(payload_json,'$.discovered')=1 END AS singleton
            FROM stage_checkpoints WHERE run_id=? AND stage='discover' AND status='succeeded'
            AND idempotency_key GLOB 'step:*' AND CASE WHEN json_valid(payload_json)
                THEN json_extract(payload_json,'$.stop_reason')='next_request_generated' END
        ), pages AS (
            SELECT CASE WHEN length(parent)=64 AND instr(parent,char(0))=0
                                  AND parent NOT GLOB '*[^0-9a-f]*' THEN parent END AS parent,
                   target_type, target, singleton
            FROM declared
        ), legacy AS (
            SELECT p.parent, COUNT(*) AS edges,
                   MIN(CASE WHEN json_valid(e.payload_json) THEN
                       CASE WHEN json_extract(e.payload_json,'$.parent_fingerprint')=p.parent
                            AND e.idempotency_key=p.parent||':'||json_extract(e.payload_json,'$.fingerprint')
                            THEN json_extract(e.payload_json,'$.fingerprint') END END) AS target
            FROM pages p JOIN stage_checkpoints e ON e.run_id=? AND e.stage='discovery_edge'
                AND e.idempotency_key>=p.parent||':' AND e.idempotency_key<p.parent||';'
            WHERE p.parent IS NOT NULL AND p.target_type IS NULL AND p.singleton
            GROUP BY p.parent
        ), candidates AS (
            SELECT CASE WHEN p.parent IS NOT NULL AND p.target_type='text' THEN p.target
                        WHEN p.target_type IS NULL AND l.edges=1 THEN l.target END AS target
            FROM pages p LEFT JOIN legacy l ON l.parent=p.parent
        ), targets AS (
            SELECT CASE WHEN typeof(target)='text' AND length(target)=64 AND instr(target,char(0))=0
                                  AND target NOT GLOB '*[^0-9a-f]*'
                        THEN target END AS target FROM candidates
        )
        SELECT MAX(t.target IS NULL) AS unverified,
               MAX(t.target IS NOT NULL AND NOT EXISTS (
                   SELECT 1 FROM stage_checkpoints o WHERE o.run_id=? AND o.stage='record_observation'
                   AND o.idempotency_key=t.target AND o.status='succeeded'
               )) AS unobserved
        FROM targets t
        """, (run_id, run_id, run_id),
    )
    return [f"pagination_target_{gap}" for gap in ("unobserved", "unverified") if row[gap]]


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
    if after_setup.get("semantic_settings", {}).get("coverage") == "observations":
        reasons.append("observation_only_coverage")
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
    reasons.extend(_pagination_evidence_gaps(state, after_run))
    if state.rows("SELECT 1 FROM responses WHERE run_id=? AND status_code=304 LIMIT 1", (after_run,)):
        # No response body means discovery coverage cannot be inferred from success alone.
        reasons.append("conditional_response_coverage_unverified")
    if after_setup and not state.rows(
        "SELECT 1 FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' AND status='succeeded' LIMIT 1",
        (after_run,),
    ):
        reasons.append("no_observations")
    return reasons
