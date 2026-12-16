"""Index-only location for a single managed workspace's authoritative request receipt."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

STAGE = "egress_request_scope"
KEY = "workspace-head-v1"


def read_head(conn: sqlite3.Connection) -> tuple[str, str] | None:
    """Return (immutable anchor run, current budget run); the pointer owns no accounting."""
    rows = conn.execute(
        "SELECT run_id,status,payload_json FROM stage_checkpoints INDEXED BY idx_stage_checkpoints_lookup "
        "WHERE stage=? AND idempotency_key=? LIMIT 2", (STAGE, KEY),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0][1] != "succeeded":
        raise ValueError("任务级请求额度位置回执不唯一或未确认")
    payload = json.loads(rows[0][2])
    if not isinstance(payload, dict) or set(payload) != {"run_id"} or not isinstance(payload["run_id"], str):
        raise ValueError("任务级请求额度位置回执无效")
    return str(rows[0][0]), str(payload["run_id"])


def require_unscoped_workspace(database: Path) -> None:
    """Before legacy setup, read only existing local disk state; never create a database."""
    if not database.is_file():
        return
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='stage_checkpoints'",
        ).fetchone():
            return  # Pre-receipt schema, no task scope supported.
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_stage_checkpoints_lookup'",
        ).fetchone() and read_head(conn) is not None:
            raise ValueError("此工作区已绑定任务级请求额度；不能关闭或更换任务")

        # Missing head is not permission to turn off an already managed workspace.
        # In a managed workspace every normal run atomically advances the head.
        receipt = conn.execute(
            "SELECT payload_json FROM stage_checkpoints "
            "WHERE run_id=(SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 1) "
            "AND stage='egress_budget' AND idempotency_key='task'",
        ).fetchone()
        if receipt:
            payload = json.loads(receipt[0])
            if not isinstance(payload, dict):
                raise ValueError("工作区请求额度回执无效")
            if payload.get("request_scope") == "task":
                raise ValueError("任务级请求额度位置缺失，不能继续运行")
