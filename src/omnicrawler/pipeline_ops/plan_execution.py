"""Persist plan nodes that a concrete run actually executed."""
from __future__ import annotations

import json
from typing import Any

PLAN_NODE_STAGE = "plan_node"

def _valid_plan_hash(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)

def mark_plan_node(state: Any, run_id: str, plan_hash: str, node_id: str) -> None:
    if not _valid_plan_hash(plan_hash) or not isinstance(node_id, str) or not node_id:
        return
    state.save_checkpoint(run_id, PLAN_NODE_STAGE, node_id, {
        "plan_hash": plan_hash, "node_id": node_id, "executed": True,
    }, status="succeeded")

def read_executed_nodes(connection: Any, run_id: str, plan_hash: str | None = None) -> list[dict[str, Any]]:
    try:
        rows = connection.execute(
            "SELECT idempotency_key,status,payload_json FROM stage_checkpoints "
            "WHERE run_id=? AND stage=? ORDER BY idempotency_key",
            (run_id, PLAN_NODE_STAGE),
        ).fetchall()
    except Exception:
        return []
    nodes: list[dict[str, Any]] = []
    for row in rows:
        key, status, payload_json = row[0], row[1], row[2]
        if isinstance(payload_json, bytes):
            payload_json = payload_json.decode("utf-8", "replace")
        try:
            payload = json.loads(payload_json) if isinstance(payload_json, str) else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict) or payload.get("executed") is not True:
            continue
        node_plan = payload.get("plan_hash")
        if plan_hash is not None and node_plan != plan_hash:
            continue
        nodes.append({"id": str(key), "status": str(status), "plan_hash": node_plan})
    return nodes
