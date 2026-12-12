"""Live policy checkpoints and offline replay share one decision transition."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from ..core.models import ExtractedRecord
from ..core.utils import json_text, parse_iso_utc
from ..quality.business_events import mapped_events
from ..quality.notification_rules import threshold_reason, validate_policy
from ..quality.semantic_changes import (
    ObservedFieldChange,
    SemanticChange,
    classify_observed_fields,
    compare_record_data,
    entity_checkpoint_key,
    historical_record_data,
    public_record_identity,
    semantic_hash,
    stored_record_identity,
)
from .field_observations import FieldHistory


def evaluate_policy(connection: sqlite3.Connection, run_id: str, record: ExtractedRecord, *,
                    task_key: str, scope: str, identity: str, before: dict[str, Any] | None,
                    notification: dict[str, Any], ignored_fields: set[str] | None,
                    cross_page: bool, now: str, baseline: bool,
                    prior_key: tuple[str, str] | None = None,
                    earlier_values: dict[str, Any] | None = None,
                    history: FieldHistory | None = None, previous_run: str | None = None) -> tuple[SemanticChange, str]:
    policy = notification.get("policy", {})
    errors = validate_policy(policy)
    if errors:
        raise ValueError("; ".join(errors))

    def policy_key(entity: str) -> str:
        return hashlib.sha256(json_text([
            task_key, scope, record.record_type, entity, "" if cross_page else record.source_url,
            notification["rule_id"], notification["target_id"], policy,
        ]).encode()).hexdigest()

    key = policy_key(identity)
    # The existing entity index finds the previous observation. Its run then
    # addresses the checkpoint primary key; no scan of all checkpoint JSON.
    old_checkpoint: tuple[str, str] | None
    if prior_key is not None:
        # A typed observation already proved which historical inferred key this was.
        # Reuse that exact checkpoint, including confirmations and cooldown.
        run, old_identity = prior_key
        old_checkpoint = (run, policy_key(old_identity))
    else:
        previous = connection.execute(
            "SELECT o.run_id, u.rowid AS cycle FROM entity_observations o JOIN runs u ON u.run_id=o.run_id "
            "WHERE o.task_key=? AND comparison_scope=? "
            "AND record_type=? AND identity=? AND o.run_id<>? AND (source_url=? OR ?) "
            "UNION ALL SELECT c.run_id, u.rowid AS cycle FROM stage_checkpoints c "
            "JOIN runs u ON u.run_id=c.run_id JOIN run_identities i ON i.run_id=c.run_id "
            "WHERE c.stage='record_deletion' AND c.idempotency_key=? AND c.run_id<>? "
            "AND i.task_key=? AND ? AND json_extract(c.payload_json, '$.comparison_scope')=? "
            "ORDER BY cycle DESC LIMIT 1",
            (task_key, scope, record.record_type, identity, run_id, record.source_url, cross_page,
             entity_checkpoint_key(record.record_type, identity), run_id, task_key, cross_page, scope),
        ).fetchone()
        old_checkpoint = (previous["run_id"], key) if previous is not None else None
    saved = connection.execute(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='record_notification_policy' "
        "AND idempotency_key=?", old_checkpoint,
    ).fetchone() if old_checkpoint is not None else None
    prior = json.loads(saved["payload_json"]) if saved is not None else _initial_state(record.data if baseline else before)
    ambiguous = False
    if saved is not None and prior_key is not None and prior_key[1] != identity:
        baseline_data = prior.get("baseline")
        ambiguous = not isinstance(baseline_data, dict) or stored_record_identity(baseline_data, record.source_url) != identity
        if not ambiguous:
            # Old untyped policy keys could have merged, for instance, 42 and "42".
            # Examine only this indexed alias at its one-time upgrade transition.
            aliases = connection.execute(
                "SELECT data_json FROM entity_observations WHERE task_key=? AND comparison_scope=? AND source_url=? "
                "AND record_type=? AND identity=?", (task_key, scope, record.source_url, record.record_type, prior_key[1]),
            )
            ambiguous = any(stored_record_identity(historical_record_data(r["data_json"]), record.source_url) != identity
                            for r in aliases)
        if ambiguous:
            prior = _initial_state(record.data)
    # Carry only the two run references of a pending candidate, not a copy of old fields.
    # Recheck the same response receipts when another cycle confirms the notification.
    pending = prior.get("field_candidate_runs")
    if history and previous_run and earlier_values is not None:
        if earlier_values:
            pending = [previous_run, run_id]
        elif (isinstance(pending, list) and len(pending) == 2 and all(isinstance(item, str) for item in pending)
              and isinstance(prior.get("baseline"), dict)):
            wanted = tuple(name for name in record.data if name not in prior["baseline"])
            earlier_values.update(history.earlier(
                pending[0], record.source_url, record.record_type, identity, record.data, wanted, pending_run=pending[1],
            ))
    state, change, reason = _advance(prior, record, policy, identity=public_record_identity(identity),
                                     ignored_fields=ignored_fields, now=now, earlier_values=earlier_values)
    if ambiguous:
        reason = "historical_identity_unverified"
    state.pop("field_candidate_runs", None)
    if (pending and earlier_values and reason in {"awaiting_confirmation", "cooldown"}
            and isinstance(change, ObservedFieldChange) and change.observed_again_after_gap):
        state["field_candidate_runs"] = pending
    connection.execute(
        "INSERT INTO stage_checkpoints(run_id,stage,idempotency_key,status,payload_json,updated_at) "
        "VALUES(?,'record_notification_policy',?,'succeeded',?,?) "
        "ON CONFLICT(run_id,stage,idempotency_key) DO UPDATE SET payload_json=excluded.payload_json,updated_at=excluded.updated_at",
        (run_id, key, json_text(state), now),
    )
    return change, reason


def _initial_state(baseline: dict[str, Any] | None) -> dict[str, Any]:
    return {"baseline": baseline, "candidate_hash": "", "candidate": None, "candidate_count": 0, "last_enqueued_at": None}


def _policy_before(change: SemanticChange, earlier_values: dict[str, Any] | None) -> dict[str, Any] | None:
    """An internal comparison only. Never merge earlier values into either recorded snapshot."""
    if isinstance(change, ObservedFieldChange) and earlier_values:
        return {**{name: earlier_values[name] for name in change.observed_again_after_gap}, **(change.before or {})}
    return change.before


def policy_events(
    change: SemanticChange, record: ExtractedRecord, mappings: dict[str, Any], now: str,
    earlier_values: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    before = _policy_before(change, earlier_values)
    if earlier_values is not None and before is not None:
        mappings = {name: rule for name, rule in mappings.items() if name in before and name in record.data}
    return mapped_events(before, record.data, mappings, identity=change.identity, source_url=record.source_url,
                         observed_at=now)


def _advance(prior: dict[str, Any], record: ExtractedRecord, policy: dict[str, Any], *,
             identity: str, ignored_fields: set[str] | None, now: str,
             earlier_values: dict[str, Any] | None = None) -> tuple[dict[str, Any], SemanticChange, str]:
    """Calculate the next checkpoint without changing the input or performing I/O."""
    state = prior.copy()
    fields = policy.get("fields", {})
    projected = {name: record.data[name] for name in fields if name in record.data} if fields else record.data
    digest = semantic_hash(projected, ignored_fields=ignored_fields)
    same_candidate = compare_record_data(state.get("candidate"), projected, ignored_fields=ignored_fields).change_type == "unchanged"
    state["candidate_count"] = min(100, state["candidate_count"] + 1) if same_candidate else 1
    state["candidate_hash"] = digest
    state["candidate"] = projected
    change = compare_record_data(state["baseline"], record.data, identity=identity, ignored_fields=ignored_fields)
    if earlier_values is not None:
        change = classify_observed_fields(change, earlier_values=earlier_values)
    reason = ""
    if change.change_type == "unchanged":
        reason = "no_change"
    elif fields:
        before = _policy_before(change, earlier_values)
        if earlier_values is not None and before is not None:
            fields = {name: rule for name, rule in fields.items() if name in before and name in record.data}
        reason = threshold_reason(before or {}, record.data, fields)
    if not reason and policy.get("event_types"):
        events = policy_events(change, record, policy.get("semantic_fields", {}), now, earlier_values)
        if not any(event["event_type"] in policy["event_types"] for event in events):
            reason = "business_event_not_matched"
    if not reason and state["candidate_count"] < policy.get("confirmations", 1):
        reason = "awaiting_confirmation"
    if not reason and state["last_enqueued_at"] is not None:
        # ★ 2026-12-04 修：`last_enqueued_at` 来自 stage_checkpoints 的 payload_json，
        #   是**持久化面**（旧版本 / 手改 / 外部工具都可能写成不带时区）。直接
        #   `fromisoformat` 得 naive，与本行的 aware `now` 相减抛 TypeError ——
        #   而这一行没有 try/except，异常会打断整条记录写入事务：用户看到的是
        #   「这一轮抓到的记录没进库」，而不是「时间戳格式不对」。
        #   与 `change_detector` 的基线恢复同一判据：持久化时间戳先过 parse_iso_utc。
        previous_at = parse_iso_utc(state["last_enqueued_at"])
        current_at = parse_iso_utc(now)
        elapsed = None if previous_at is None or current_at is None else (current_at - previous_at).total_seconds()
        if elapsed is not None and elapsed < policy.get("cooldown_seconds", 0):
            reason = "cooldown"
    if not reason:
        state["baseline"] = record.data
        state["last_enqueued_at"] = now
    return state, change, reason


def preview_notification_policy(history: list[dict[str, Any]], previous_policy: dict[str, Any],
                                proposed_policy: dict[str, Any]) -> dict[str, Any]:
    """Replay one entity from its first observation, one complete snapshot per cycle.

    Each JSON fixture row has observed_at (ISO timestamp) and data (record object).
    The first observation seeds both simulations, never a delivery. No baseline
    or delivery checkpoint is imported. A gap invalidates subsequent decisions:
    the omitted event might have changed a baseline, confirmation, or cooldown.
    Neither record values nor notification destinations appear in the report.
    """
    if not isinstance(history, list):
        raise ValueError("history must be a list of observations")
    policies = {"previous": previous_policy, "proposed": proposed_policy}
    for label, policy in policies.items():
        errors = validate_policy(policy)
        if errors:
            raise ValueError(f"{label}: {'; '.join(errors)}")
    counts = {key: {"would_send": 0, "suppressed": 0, "insufficient_evidence": 0} for key in policies}
    states: dict[str, dict[str, Any]] = {}
    decisions: list[dict[str, Any]] = []
    last_at = None
    gap = False
    for index, row in enumerate(history):
        data = row.get("data") if isinstance(row, dict) else None
        timestamp = row.get("observed_at") if isinstance(row, dict) else None
        current_at = parse_iso_utc(timestamp)
        problem = ""
        if gap:
            problem = "incomplete_history"
        elif not isinstance(data, dict):
            problem = "missing_record_data"
        elif current_at is None:
            problem = "invalid_observed_at"
        elif last_at is not None and current_at < last_at:
            problem = "out_of_order"
        if problem:
            gap = True
        decision: dict[str, Any] = {"index": index}
        for label, policy in policies.items():
            if problem:
                status, reason = "insufficient_evidence", problem
            else:
                assert isinstance(data, dict) and isinstance(timestamp, str)
                prior = states[label] if index else _initial_state(data)
                states[label], _, reason = _advance(prior, ExtractedRecord("", "preview", data), policy,
                                                    identity="preview", ignored_fields=None, now=timestamp)
                if index == 0:
                    status, reason = "insufficient_evidence", "baseline_only"
                elif reason in {"numeric_value_unavailable", "relative_baseline_zero"}:
                    status = "insufficient_evidence"
                else:
                    status = "suppressed" if reason else "would_send"
            counts[label][status] += 1
            decision[label] = {"status": status, "reason": reason}
        decisions.append(decision)
        last_at = current_at
    return {
        "mode": "preview", "observation_count": len(history), "counts": counts, "decisions": decisions,
        "reason": "" if history else "no_observations",
    }
