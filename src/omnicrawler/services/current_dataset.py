"""Rebuild the current live dataset from persisted semantic history."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core.config import AppConfig


def _atomic_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=".current-")
    temporary = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_history(database: Path) -> list[sqlite3.Row]:
    if not database.is_file():
        raise ValueError("工作区状态库不存在，不能重建当前数据集")
    uri = f"file:{database}?mode=ro"
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.row_factory = sqlite3.Row
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='semantic_changes'"
        ).fetchone()
        if exists is None:
            raise ValueError("状态库没有语义历史，不能重建当前数据集")
        return list(connection.execute(
            "SELECT id,run_id,source_url,record_type,identity,change_type,after_json,created_at "
            "FROM semantic_changes ORDER BY id"
        ))


def materialize_current_dataset(config: AppConfig, destination: Path | None = None) -> dict[str, Any]:
    """Write a stable, deduplicated dataset of the latest non-removed entities."""
    workspace = config.workspace.resolve()
    target = (destination if destination is not None else workspace / "current").expanduser().resolve()
    rows = _read_history(workspace / "state.sqlite3")
    order: dict[tuple[str, str], int] = {}
    latest: dict[tuple[str, str], sqlite3.Row] = {}
    for row in rows:
        key = (str(row["record_type"] or ""), str(row["identity"]))
        order.setdefault(key, int(row["id"]))
        latest[key] = row
    records: list[dict[str, Any]] = []
    active: dict[tuple[str, str], sqlite3.Row] = {}
    for key in sorted(latest, key=lambda item: order[item]):
        row = latest[key]
        if row["change_type"] == "removed":
            continue
        raw = row["after_json"]
        if not raw:
            continue
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("语义历史中的当前记录不是对象")
        active[key] = row
        identity = str(row["identity"])
        records.append({
            "record_id": identity.partition(":")[2] or identity,
            "identity": identity,
            "run_id": row["run_id"],
            "source_url": row["source_url"],
            "record_type": row["record_type"],
            "created_at": row["created_at"],
            "data": data,
        })
    payload = b"".join(
        (json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        for record in records
    )
    digest = hashlib.sha256(payload).hexdigest()
    output = target / "output"
    records_path = output / "records.jsonl"
    summary_path = output / "summary.json"
    summary = {
        "format": "omnicrawler-current-dataset-v1",
        "generated_at": datetime.now(UTC).isoformat(),
        "records": len(records),
        "records_sha256": digest,
        "source_run_id": rows[-1]["run_id"] if rows else None,
        "history_rows": len(rows),
        "active_entities": len(active),
        "removed_entities": len(latest) - len(active),
        "files": {"jsonl": str(records_path)},
    }
    _atomic_bytes(records_path, payload)
    _atomic_bytes(summary_path, (json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return {
        "status": "materialized",
        "records": len(records),
        "records_sha256": digest,
        "records_path": str(records_path),
        "summary_path": str(summary_path),
        "source_run_id": summary["source_run_id"],
        "removed_entities": summary["removed_entities"],
    }
