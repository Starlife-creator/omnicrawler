"""Bind a declared pair of local JSON arrays to one finished run and its archived row receipts."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from ..core.archived_source import read_archived_source
from ..core.config import AppConfig
from ..core.models import CrawlRequest
from ..pipeline._run import _comparison_scope
from ..templates.capture import config_digest
from .delivery_views import load_unique_json

_BYTES = 1_048_576


def _checkpoint(db: sqlite3.Connection, run: str, stage: str, key: str) -> dict[str, Any]:
    row = db.execute(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage=? AND idempotency_key=? "
        "AND status='succeeded' AND length(CAST(payload_json AS BLOB))<=?", (run, stage, key, 2 * _BYTES),
    ).fetchone()
    data = load_unique_json(row[0]) if row else None
    if not isinstance(data, dict):
        raise ValueError
    return data


def _rows(
    config: AppConfig, db: sqlite3.Connection, run: str, response: dict[str, Any], name: str,
) -> list[dict[str, str]]:
    # Derive the declared import URI, not the current input file's contents or metadata.
    if not isinstance(name, str) or Path(name).name != name or not name.lower().endswith(".json"):
        raise ValueError
    url = (config.path.parent / name).as_uri()
    key = CrawlRequest(url).fingerprint
    if (response["request_fingerprint"] != key or response["url"] != url or response["final_url"] != url
            or response["status_code"] != 200 or response["content_type"] != "application/json"):
        raise ValueError
    observation = _checkpoint(db, run, "record_observation", key)
    observed = observation.get("records")
    if (observation.get("content_sha256") != response["content_sha256"] or observation.get("final_url") != url
            or not isinstance(observed, list) or not 1 <= len(observed) <= 2000):
        raise ValueError
    workspace = config.workspace.resolve()
    archived, _ = read_archived_source(
        workspace / "raw", workspace, response, min(_BYTES, config.section("http")["max_response_bytes"]),
        label="JSON", suffixes={".json"},
    )
    rows = load_unique_json(archived.body)
    if not isinstance(rows, list) or len(rows) != len(observed):
        raise ValueError
    for row, receipt in zip(rows, observed, strict=True):
        if (not isinstance(row, dict) or receipt.get("data") != row
                or receipt.get("record_type") != "json_item" or receipt.get("source_url") != url
                or any(not isinstance(value, str) for value in row.values())):
            raise ValueError
    return rows


def read_local_pair(
    config: AppConfig, db: sqlite3.Connection, run: str, selection: tuple[int, int],
) -> tuple[list[dict[str, str]], list[dict[str, str]], str]:
    left, right, finished, _, _ = read_local_snapshot(config, db, run, selection)
    return left, right, finished


def read_local_snapshot(
    config: AppConfig, db: sqlite3.Connection, run: str, selection: tuple[int, int],
) -> tuple[list[dict[str, str]], list[dict[str, str]], str, str, str]:
    """Return rows and verified raw digests in role order within the caller's transaction."""
    if sorted(selection) != [1, 2] or any(type(pos) is not int for pos in selection):
        raise ValueError
    source = config.section("source")
    files = source.get("local_files")
    if (config.source_kind != "file" or source.get("local_root") or not isinstance(files, list)
            or len(files) != 2 or config.section("storage")["objects"].get("backend") != "local"):
        raise ValueError
    task_id = str(config.section("project").get("task_id", ""))
    task_key = "id:" + task_id if task_id else "legacy:" + config.project_name
    finished = db.execute(
        "SELECT finished_at FROM runs JOIN run_identities USING(run_id) "
        "WHERE run_id=? AND task_key=? AND status='succeeded' AND finished_at IS NOT NULL", (run, task_key),
    ).fetchone()
    setup = _checkpoint(db, run, "setup", "setup")
    if (not finished or setup.get("config_sha256") != config_digest(config)
            or setup.get("comparison_scope") != _comparison_scope(config)):
        raise ValueError
    sources = db.execute(
        "SELECT request_fingerprint, url, final_url, status_code, content_type, charset, size_bytes, "
        "content_sha256, raw_path FROM responses WHERE run_id=? LIMIT 3", (run,),
    ).fetchall()
    by_url = {row["url"]: dict(row) for row in sources}
    if len(sources) != 2 or len(by_url) != 2 or sources[0]["content_sha256"] == sources[1]["content_sha256"]:
        raise ValueError
    lists = [_rows(config, db, run, by_url[(config.path.parent / name).as_uri()], name) for name in files]
    left, right = selection[0] - 1, selection[1] - 1
    hashes = [by_url[(config.path.parent / name).as_uri()]["content_sha256"] for name in files]
    return lists[left], lists[right], finished[0], hashes[left], hashes[right]
