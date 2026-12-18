"""Read-only, rebuildable dependency edges from persisted delivery evidence."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from ..core.run_state import SUCCESS_RUN_STATES
from ..quality.delivery_privacy import KINDS, DeliveryPrivacy
from ..security.redaction import redact_log_text

_PRIVACY = DeliveryPrivacy(enabled=True, kinds=frozenset(KINDS))


def _safe_url(value: object, policy: DeliveryPrivacy) -> str:
    return str(policy.sanitize(redact_log_text(str(value or ""))))


def record_dependency_report(
    workspace: Path, run_id: str, *, privacy: DeliveryPrivacy | None = None,
) -> dict[str, Any]:
    """Rebuild observation-to-delivery edges without writing an index.

    delivery.status == "published" means a successful default export commit
    exists. For those reports delivery.current_verified is the strict rolling
    readback (verified_rolling_delivery): current files still match a terminal
    succeeded receipt. It is false for replaced, corrupt or missing files and
    for partial_success runs because strict readback accepts only succeeded;
    status == "complete" describes dependency-edge completeness, not current
    readability. This report uses separate read-only connections, not one
    transaction snapshot, and active WAL may touch the SQLite shm sidecar.
    """
    from .occurrence_lineage import read_record_occurrences
    from .workspace_databases import stable_readonly_sqlite_uri

    policy = privacy if privacy is not None else _PRIVACY
    path = workspace / "state.sqlite3"
    if not path.is_file() or path.is_symlink():
        raise FileNotFoundError("state.sqlite3")
    with closing(sqlite3.connect(stable_readonly_sqlite_uri(path), uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        run = db.execute("SELECT status, finished_at FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run is None:
            raise ValueError("运行不存在")
        identity = db.execute("SELECT task_key FROM run_identities WHERE run_id=?", (run_id,)).fetchone()
        task_key = str(identity["task_key"]) if identity is not None else None
        rows = [dict(row) for row in db.execute(
            "SELECT record_id, source_url, record_type, data_json FROM records WHERE run_id=? "
            "ORDER BY created_at, record_id", (run_id,),
        )]
        commit = db.execute(
            "SELECT status, result_json FROM export_commits WHERE run_id=? AND idempotency_key=? "
            "AND exporter='default'", (run_id, run_id + ":export:default"),
        ).fetchone()
        delivery: dict[str, Any] = {"status": "not_published", "run_id": run_id}
        if commit is not None and commit["status"] == "succeeded":
            try:
                result = json.loads(commit["result_json"])
                files = result.get("files") if isinstance(result, dict) else None
                keys = sorted(str(key) for key in files) if isinstance(files, dict) else []
            except (TypeError, ValueError):
                keys = []
            delivery = {"status": "published", "run_id": run_id, "file_keys": keys}
        delivered = bool(
            delivery["status"] == "published" and run["status"] in SUCCESS_RUN_STATES and run["finished_at"]
        )
        omitted_reason = None if delivered else "no_finished_successful_default_delivery"

    if delivery["status"] == "published":
        from .verified_delivery import verified_rolling_delivery
        delivery["current_verified"] = bool(verified_rolling_delivery(workspace, run_id))

    records: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    unverified: list[dict[str, str]] = []
    for row in rows:
        trace = read_record_occurrences(workspace, run_id, row["record_id"])
        observations = trace.get("observations", []) if trace.get("status") == "verified" else []
        source_url = _safe_url(row["source_url"], policy)
        record_summary = {
            "record_id": row["record_id"],
            "source_url": source_url,
            "record_type": row["record_type"],
            "stored_data_sha256": hashlib.sha256(str(row["data_json"]).encode("utf-8")).hexdigest(),
            "observation_count": len(observations),
            "distinct_sources": int(trace.get("distinct_sources", 0)) if observations else 0,
            "status": "verified" if observations else "unverified",
        }
        records.append(record_summary)
        if not observations:
            unverified.append({"record_id": row["record_id"], "reason": "no_verified_source_observation"})
            continue
        if not delivered:
            continue
        for observation in observations:
            source: dict[str, Any] = {
                "basis": observation.get("basis"),
                "source": observation.get("source"),
                "version_sha256": observation.get("version_sha256"),
            }
            for key in ("response_id", "event_id", "scope", "item", "item_path", "slot", "producer",
                        "producer_version", "dataset", "source_key", "producer_sha256", "rule_sha256"):
                if key in observation:
                    source[key] = observation[key]
            edge: dict[str, Any] = {
                "kind": "delivered_record_from_observation",
                "run_id": run_id,
                "record_id": row["record_id"],
                "source_url": source_url,
                "record_type": row["record_type"],
                "field_names": sorted(observation.get("field_sha256", {})),
                "field_sha256": observation.get("field_sha256", {}),
                "from": source,
            }
            if isinstance(observation.get("fields"), dict):
                edge["field_coordinates"] = observation["fields"]
            if "delivery_disposition" in observation:
                edge["delivery_disposition"] = observation["delivery_disposition"]
            if "observation_disposition" in observation:
                edge["observation_disposition"] = observation["observation_disposition"]
            edges.append(edge)

    missing = unverified if delivered else []
    scope = ({"task_key": task_key} if task_key is not None else {"run_id": run_id})
    recompute_scope = {**scope, "authorization_checked": False} if missing else None
    status = "not_delivered" if not delivered else ("complete" if not missing else "incomplete")
    return {
        "version": 1,
        "run_id": run_id,
        "run_status": run["status"],
        "task_key": task_key,
        "scope_basis": "run_identities.task_key",
        "authorization_checked": False,
        "delivery": delivery,
        "edges_omitted_reason": omitted_reason,
        "status": status,
        "records": records,
        "unverified_records": unverified,
        "edges": edges,
        "missing": missing,
        "requires_full_recompute": bool(missing),
        "recompute_scope": recompute_scope,
    }
