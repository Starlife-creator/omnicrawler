"""Rebuild the current live dataset from persisted semantic history."""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core.comparison_scope import _comparison_scope
from ..core.config import AppConfig
from ..core.file_lock import file_lock

_FORMAT = "omnicrawler-current-dataset-v1"


def _checked(path: Path) -> tuple[str, str] | None:
    """Only rotate a complete materialization. Never adopt a normal task's output."""
    if not os.path.lexists(path):
        return None
    if (not path.is_dir() or path.resolve() != path
            or {p.name for p in path.iterdir()} != {"records.jsonl", "summary.json"}
            or any(not p.is_file() or p.resolve() != p for p in path.iterdir())):
        raise ValueError("输出目录包含其他交付或链接，另选空目录")
    metadata = (path / "summary.json").read_bytes()
    summary = json.loads(metadata)
    with (path / "records.jsonl").open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if not isinstance(summary, dict) or summary.get("format") != _FORMAT or summary.get("records_sha256") != digest:
        raise ValueError("旧数据集标识或摘要不符，保留现场")
    return digest, hashlib.sha256(metadata).hexdigest()


def _retire(path: Path, expected: tuple[str, str]) -> None:
    # Isolate cleanup from recovery. A crash here must not invalidate the new pair.
    if _checked(path) != expected:
        raise ValueError("旧版已变，保留两份数据集")
    retired = path.with_name(".current-retired-" + uuid.uuid4().hex)
    path.rename(retired)
    with contextlib.suppress(OSError):
        for name in ("records.jsonl", "summary.json"):
            (retired / name).unlink()
        retired.rmdir()


def _write_snapshot(database: Path, stage: Path, output: Path, task: str, scope: str) -> dict[str, Any]:
    digest = hashlib.sha256()
    count = removed = 0
    with contextlib.closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA temp_store=FILE")
        db.execute("BEGIN")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='semantic_changes'").fetchone():
            raise ValueError("状态库没有语义历史，不能重建当前数据集")
        db.execute("""CREATE TEMP TABLE eligible(run_id TEXT PRIMARY KEY)""")
        db.execute("""
            INSERT INTO eligible
            SELECT r.run_id FROM runs r LEFT JOIN run_identities i ON i.run_id=r.run_id
            JOIN stage_checkpoints s ON s.run_id=r.run_id AND s.stage='setup' AND s.idempotency_key='setup'
            WHERE coalesce(i.task_key,'legacy:' || r.project_name)=?
              AND json_extract(s.payload_json,'$.comparison_scope')=? AND r.status='succeeded'
        """, (task, scope))
        db.execute("CREATE TEMP VIEW scoped AS SELECT * FROM semantic_changes WHERE run_id IN eligible")
        total = db.execute("SELECT COUNT(*) FROM scoped").fetchone()[0]
        if not total:
            raise ValueError("没有匹配本任务和比较范围的成功历史，保留已有交付")
        last = db.execute("SELECT run_id FROM scoped ORDER BY id DESC LIMIT 1").fetchone()
        # Sort only keys and row IDs on disk. Fetch each winning payload once.
        rows = db.execute("""
            WITH versions AS (
                SELECT min(id) AS first_id, max(id) AS last_id FROM scoped
                GROUP BY coalesce(record_type, ''), identity
            )
            SELECT h.run_id,h.source_url,h.record_type,h.identity,h.change_type,h.after_json,h.created_at
            FROM (SELECT last_id FROM versions ORDER BY first_id LIMIT -1) v
            CROSS JOIN semantic_changes h ON h.id = v.last_id
        """)
        with (stage / "records.jsonl").open("xb") as stream:
            for row in rows:
                if row["change_type"] == "removed":
                    removed += 1
                    continue
                data = json.loads(row["after_json"] or "null")
                if not isinstance(data, dict):
                    raise ValueError("语义历史中的当前记录不是对象")
                identity = str(row["identity"])
                record = dict(record_id=identity.partition(":")[2] or identity, identity=identity,
                              run_id=row["run_id"], source_url=row["source_url"], record_type=row["record_type"],
                              created_at=row["created_at"], data=data)
                line = (json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
                stream.write(line)
                digest.update(line)
                count += 1
    owner = hashlib.sha256(json.dumps([str(database), task, scope]).encode()).hexdigest()
    if output.exists():
        existing = json.loads((output / "summary.json").read_bytes())
        if existing.get("origin_sha256") != owner:
            raise ValueError("旧数据集归属不同或未知，请另选输出目录")
    records = str(output / "records.jsonl")
    summary = dict(format=_FORMAT, origin_sha256=owner, generated_at=datetime.now(UTC).isoformat(), history_rows=total,
                   active_entities=count, files={"jsonl": records}, records=count, records_sha256=digest.hexdigest(),
                   source_run_id=last[0] if last else None, removed_entities=removed)
    (stage / "summary.json").write_bytes((json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode())
    return dict(status="materialized", records=count, records_sha256=digest.hexdigest(), records_path=records,
                summary_path=str(output / "summary.json"), source_run_id=summary["source_run_id"], removed_entities=removed)


def materialize_current_dataset(config: AppConfig, destination: Path | None = None) -> dict[str, Any]:
    """Build off to the side, then swap the pair under one writer lock."""
    workspace = config.workspace.resolve()
    database = workspace / "state.sqlite3"
    if not database.is_file():
        raise ValueError("工作区状态库不存在，不能重建当前数据集")
    target = (destination if destination is not None else workspace / "current").expanduser().resolve()
    output = target / "output"
    previous = target / ".current-previous"
    lock = target / ".current.lock"
    if (target == workspace or target.is_relative_to(workspace / "output") or workspace.is_relative_to(output)
            or (target / "state.sqlite3").exists() or lock.resolve() != lock):
        raise ValueError("不能覆盖任务工作区或原始交付，请另选目录")
    with file_lock(lock):
        if prior := _checked(previous):
            if _checked(output):
                _retire(previous, prior)
            else:
                previous.rename(output)
        replace = _checked(output)
        with tempfile.TemporaryDirectory(dir=target, prefix=".current-stage-") as name:
            stage = Path(name)
            task_id = config.section("project").get("task_id")
            task = "id:" + str(task_id) if task_id else "legacy:" + config.project_name
            result = _write_snapshot(database, stage, output, task, _comparison_scope(config))
            if replace:
                output.rename(previous)
            try:
                if replace and _checked(previous) != replace:
                    raise ValueError("构建期间旧数据集被修改，已停止发布")
                stage.rename(output)
            except BaseException:
                if replace and not os.path.lexists(output):
                    previous.rename(output)
                raise
            if replace:
                _retire(previous, replace)
            return result
