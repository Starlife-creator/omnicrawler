"""Confirm missing entities only after a complete, comparable collection finishes."""
from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from ..core.config import AppConfig
from ..core.utils import json_text, utcnow
from ..quality.semantic_changes import compare_record_data, entity_checkpoint_key, semantic_hash
from ..review.run_compare import compare_runs
from ..state import StateStore
from ..state.notification_queue import enqueue_event
from .record_notifications import notification_binding


def _removal_evidence(
    state: StateStore, task_key: str, run_id: str, provisional: str | None,
) -> tuple[dict[str, Any], dict[str, tuple[str, dict[str, Any]]]]:
    """A partial pass establishes presence, never absence or a new complete baseline."""
    histories = state.conn.execute(
        "SELECT r.run_id FROM runs r JOIN run_identities i ON i.run_id=r.run_id "
        "WHERE i.task_key=? AND r.rowid<(SELECT rowid FROM runs WHERE run_id=?) "
        "AND NOT EXISTS (SELECT 1 FROM stage_checkpoints m WHERE m.run_id=r.run_id "
        "AND m.stage='record_observation' AND m.status='unverified') "
        "AND (r.status IN ('succeeded','completed') OR EXISTS ("
        "SELECT 1 FROM stage_checkpoints c WHERE c.run_id=r.run_id "
        "AND c.stage='record_removal' AND c.idempotency_key='finalize' AND c.status='succeeded' "
        "AND json_extract(c.payload_json, '$.collection_complete')=1)) "
        "ORDER BY r.rowid DESC", (task_key, run_id),
    )
    result: dict[str, Any] = {"removed": 0, "reasons": ["baseline"]}
    evidence: dict[str, tuple[str, dict[str, Any]]] = {}
    for row in histories:
        previous = row["run_id"]
        comparison = compare_runs(state, previous, run_id, provisional_collection_status=provisional)
        reasons = comparison["deletion_confirmation_reasons"]
        if "before_run" in result and {"scope_changed_or_unknown", "identity_contract_changed"}.intersection(reasons):
            break  # Never carry presence across a different scope or identity contract.
        result.setdefault("before_run", previous)
        result["reasons"] = reasons
        if reasons:
            return result, {}  # No tombstones or events while current coverage is unproven.
        for item in comparison["changes"]:
            if item["change_type"] == "removed" and item.get("confirmed") is True:
                # Most recent positive value/source wins, even if that pass was partial.
                evidence.setdefault(item["identity"], (previous, item))
        receipt = (state.checkpoint(previous, "record_removal", "finalize") or {}).get("payload", {})
        if receipt.get("collection_complete") or (
            not comparison["addition_baseline_reasons"] and "previous_pages_not_revisited" not in receipt.get("reasons", ())
        ):
            break
    if provisional is not None and not result["reasons"]:
        # Collection is durable before delivery; do not repeat removals if its exporter fails.
        result["collection_complete"] = True
    return result, evidence


@contextmanager
def _removal_transaction(state: StateStore) -> Iterator[None]:
    """Own a fresh writer transaction or only a savepoint in the caller's snapshot."""
    with state._lock:
        db = state.conn
        if not db.in_transaction:
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield
            return

        # A plain 'with db' would commit the caller's BEGIN even on a cached return.
        db.execute("SAVEPOINT finalize_removed")
        try:
            yield
            db.execute("RELEASE finalize_removed")
        except BaseException as exc:
            # RAISE(ROLLBACK) can already have removed the entire transaction.
            if db.in_transaction:
                try:
                    db.execute("ROLLBACK TO finalize_removed")
                    db.execute("RELEASE finalize_removed")
                except sqlite3.Error as cleanup:
                    exc.add_note(f"删除确认保存点清理失败，请回滚外层事务: {cleanup}")
            raise


def finalize_removed(
    config: AppConfig, state: StateStore, run_id: str, *,
    provisional_collection_status: str | None = None,
) -> dict[str, Any]:
    """Atomically retain the fact, presence tombstone and durable target event."""
    binding = notification_binding(config)
    if config.section("updates").get("notifications", {}).get("include_removed") is not True:
        return {"removed": 0, "reasons": ["disabled"]}
    with _removal_transaction(state):
        # Bind history selection, comparison, event identity and tombstones to the same snapshot.
        task_key, scope = state._observation_context(run_id)
        if not task_key.startswith("id:") or not scope or not config.section("updates").get("identity_fields"):
            return {"removed": 0, "reasons": ["stable_identity_required"]}
        saved = state.checkpoint(run_id, "record_removal", "finalize")
        if saved is not None:
            return saved["payload"]
        result, evidence = _removal_evidence(state, task_key, run_id, provisional_collection_status)
        now = utcnow()
        for previous, item in evidence.values():
            record_type, identity = item["identity"].split("|", 1)
            source_url = item["source_url"]
            change = compare_record_data(item["before"], None, identity=identity)
            # Persist confirmed removal even when no outbound notices are configured.
            if binding:
                details = {**change.to_dict(), "confirmed": True, "before_run": previous,
                           "before_source_urls": item["before_source_urls"]}
                event_id = uuid.uuid5(uuid.NAMESPACE_URL, json_text([run_id, task_key, scope, record_type, identity, "removed"])).hex
                event = {
                    "envelope_version": 1, "source_kind": "record_fields", "event_id": event_id,
                    "rule_id": binding["rule_id"], "rule_name": binding["name"], "task_key": task_key,
                    "run_id": run_id, "comparison_scope": scope, "config_sha256": binding["config_sha256"],
                    "url": source_url, "detected_at": now, "previous_hash": semantic_hash(item["before"]),
                    "current_hash": None, "previous_content": json_text(item["before"]), "current_content": None,
                    "diff_summary": "removed", "notification_eligible": True, "suppression_reason": "",
                    "details": details, "observed_change_type": "removed",
                }
                enqueue_event(state.conn, binding["rule_id"], event, targets=[binding["target_id"]], desktop=False)
            state.conn.execute(
                "INSERT INTO semantic_changes(run_id,source_url,record_type,identity,change_type,similarity,"
                "added_json,removed_json,modified_json,before_json,after_json,baseline,created_at) "
                "VALUES(?,?,?,?,'removed',0,'[]',?,'[]',?,NULL,0,?)",
                (run_id, source_url, record_type, identity, json_text(change.removed_fields), json_text(item["before"]), now),
            )
            payload = {"comparison_scope": scope, "task_key": task_key, "record_type": record_type,
                       "identity": identity, "source_url": source_url, "before_run": previous, "before": item["before"]}
            state.conn.execute(
                "INSERT INTO stage_checkpoints(run_id,stage,idempotency_key,status,payload_json,updated_at) "
                "VALUES(?,'record_deletion',?,'succeeded',?,?)",
                (run_id, entity_checkpoint_key(record_type, identity), json_text(payload), now),
            )
            result["removed"] += 1
        state.conn.execute(
            "INSERT INTO stage_checkpoints(run_id,stage,idempotency_key,status,payload_json,updated_at) "
            "VALUES(?,'record_removal','finalize','succeeded',?,?)", (run_id, json_text(result), now),
        )
        return result
