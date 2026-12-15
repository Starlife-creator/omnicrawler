"""Opt-in references between two closed, literal public catalog tasks."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core.config import load_config
from ..core.file_lock import file_lock
from .column_preview import _PRIVACY, _checkpoint, _column_snapshot, _digest, _source
from .coverage_inputs import _read
from .delivery_views import load_unique_json
from .revision_export import _write

_KEYS = ["namespace", "sku", "variant", "region", "currency", "tax", "unit"]
_LIMITS = {"maker": 2592000, "model": 2592000, "price": 3600}
_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, KeyError, IndexError, AttributeError,
           RecursionError, OverflowError, UnicodeError)


def _now() -> datetime:
    return datetime.now(UTC)


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("目录任务、授权或交付证据不符合复用条件")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _task(path: Path) -> tuple[dict[str, Any], str]:
    """Check the literal profile before expanding any application config."""
    raw = _read(str(path), 16384)
    data = load_unique_json(raw)
    project = data["project"]
    name, task = project["name"], project["task_id"]
    for token in (name, task):
        _require(isinstance(token, str) and re.fullmatch(r"[\w.-]{1,80}", token) is not None)
    names = set(data["extract"]["fields"])
    _require(set(_KEYS) <= names <= set(_KEYS) | set(_LIMITS))
    expected = {
        "project": {"name": name, "workspace": "work", "task_id": task, "root": "."},
        "source": {"kind": "file", "local_files": ["catalog.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {k: {"path": k} for k in names}},
        "updates": {"identity_fields": _KEYS},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    _require(_digest(data) == _digest(expected))
    return data, raw


def _verified(path: Path) -> tuple[dict[str, Any], dict[str, str]]:
    data, raw = _task(path)
    config = load_config(path, yaml_text=raw)
    work = path.parent / "work"
    _require(config.path == path and config.workspace == work and work.resolve(strict=True) == work)
    source = path.parent / "catalog.json"
    body = _read(str(source), 65536).encode()
    values, = load_unique_json(body)
    _require(isinstance(values, dict) and values.keys() == data["extract"]["fields"].keys())
    _require(all(isinstance(v, str) and 0 < len(v) <= 128 and v.isprintable() and v.strip() == v
                 for v in values.values()) and _PRIVACY.sanitize(values) == values)
    with _column_snapshot(config) as db:
        run = db.execute("SELECT * FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        _require(run["status"] == "succeeded" and run["config_path"] == str(path))
        rid = run["run_id"]
        _require(not db.execute("SELECT 1 FROM record_edits LIMIT 1").fetchone()
                 and not db.execute("SELECT 1 FROM column_revisions LIMIT 1").fetchone())
        record, = db.execute("SELECT * FROM records WHERE run_id=? LIMIT 2", (rid,)).fetchall()
        response, = db.execute("SELECT * FROM responses WHERE run_id=? LIMIT 2", (rid,)).fetchall()
        key = rid + ":export:default"
        commit, = db.execute("SELECT result_json FROM export_commits WHERE run_id=? AND exporter='default' "
                             "AND idempotency_key=? AND status='succeeded' LIMIT 2", (rid, key)).fetchall()
        result = load_unique_json(commit[0])
        _require(result["records"] == 1 and result["responses"] == 1 and result["errors"] == 0)
        filename = work / "output" / "records.jsonl"
        _require(result["files"]["jsonl"] == str(filename))
        line = _read(str(filename), 262144).encode()
        saved = _checkpoint(db, rid, "export_input", key)["output_receipts"]["records.jsonl"]
        _require(saved == {"sha256": _sha(line), "size": len(line)})
        payload = load_unique_json(line)
        record_id = record["record_id"]
        fp, archive, observations, _, _ = _source(db, config, rid, record_id)
        _require(archive.body == body and record["request_fingerprint"] == fp == response["request_fingerprint"])
        _require(source.as_uri() == response["url"] == response["final_url"] == record["source_url"])
        _require(payload["run_id"] == rid and payload["record_id"] == record_id and payload["request_fingerprint"] == fp)
        _require(values == load_unique_json(record["data_json"]) == payload["data"]
                 and len(observations) == 1 and observations[0]["data"] == values)
        evidence = load_unique_json(record["evidence_json"])
        _require(_digest(evidence) == _digest(payload["evidence"]))
        for k, v in values.items():
            proof = evidence[k]
            _require(proof["matches"] == 1 and proof["path"] == k and proof["raw_value"] == proof["clean_value"] == v)
        observed = response["fetched_at"]
        _require(datetime.fromisoformat(run["started_at"]) <= datetime.fromisoformat(observed)
                 <= datetime.fromisoformat(run["finished_at"]) <= _now())
    binding = {"task": data["project"]["task_id"], "path_sha256": _digest(str(path)), "config_sha256": _sha(raw.encode()),
               "run": rid, "record": record_id, "source_sha256": _sha(body), "delivery_sha256": _sha(line),
               "evidence_sha256": _digest(evidence), "observed_at": observed}
    return binding, values


def _plan(source: Path, target: Path, ttl: dict[str, int]) -> tuple[dict[str, Any], dict[str, str]]:
    _require(bool(ttl) and all(k in _LIMITS and type(v) is int and 0 < v <= _LIMITS[k] for k, v in ttl.items()))
    a, row = _verified(source)
    b, other = _verified(target)
    _require(a["task"] != b["task"] and source.parent != target.parent)
    _require(all(row[k] == other[k] for k in _KEYS))
    _require(set(ttl) <= row.keys() - other.keys())
    plan = {"format": "public-catalog-v1", "source": a, "target": b, "ttl_seconds": ttl,
            "scope_sha256": _digest({k: row[k] for k in _KEYS}), "observed_at": a["observed_at"]}
    return plan, {k: row[k] for k in ttl}


def _active(plan: dict[str, Any]) -> list[str]:
    age = (_now() - datetime.fromisoformat(plan["observed_at"])).total_seconds()
    return sorted(k for k, ttl in plan["ttl_seconds"].items() if 0 <= age < ttl)


def grant(source: Path, target: Path, fields: list[str], *, confirm: str | None = None) -> dict[str, Any]:
    """Explicit source-owner confirmation pins both runs and the allowed field lifetimes."""
    source, target = source.absolute(), target.absolute()
    try:
        ttl: dict[str, int] = {}
        for field in fields:
            name, seconds = field.split("=")
            _require(name not in ttl and re.fullmatch("[1-9][0-9]{0,6}", seconds) is not None)
            ttl[name] = int(seconds)
        plan, _ = _plan(source, target, ttl)
        digest = _digest(plan)
        if confirm is None:
            return {**plan, "status": "preview", "confirm_sha256": digest, "fresh_fields": _active(plan)}
        _require(confirm == digest and bool(_active(plan)))
        document = {"plan": plan, "nonce": secrets.token_hex(16)}
        gid = _digest(document)
        work = source.parent / "work"
        _write({"grant_id": gid}, work / f"fact-{gid}.lock")
        _write(document, work / f"fact-grant-{gid}.json")
        return {"status": "granted", "grant_id": gid, "plan_sha256": digest}
    except _ERRORS:
        raise ValueError("请核对公开目录任务、字段期限、范围和交付证据") from None


def _permission(source: Path, gid: str, *, revoking: bool = False) -> dict[str, Any]:
    _require(re.fullmatch("[0-9a-f]{64}", gid) is not None)
    work = source.parent / "work"
    permit = load_unique_json(_read(str(work / f"fact-grant-{gid}.json"), 16384))
    _require(_digest(permit) == gid and permit["plan"]["source"]["path_sha256"] == _digest(str(source)))
    _require(revoking or not os.path.lexists(work / f"fact-revoked-{gid}.json"))
    return dict(permit["plan"])


def _lock_path(source: Path, gid: str) -> Path:
    path = source.parent / "work" / f"fact-{gid}.lock"
    _require(path.resolve(strict=True) == path and path.is_file() and path.stat().st_nlink == 1)
    return path


def revoke(source: Path, gid: str) -> dict[str, Any]:
    """A revocation must still work after a task or its original data has changed."""
    source = source.absolute()
    work = source.parent / "work"
    try:
        _permission(source, gid, revoking=True)
        with file_lock(_lock_path(source, gid)):
            _permission(source, gid, revoking=True)
            marker = work / f"fact-revoked-{gid}.json"
            if not os.path.lexists(marker):
                _write({"revoked_at": _now().isoformat(), "grant_id": gid}, marker)
            _require(load_unique_json(_read(str(marker), 1024))["grant_id"] == gid)
    except _ERRORS:
        raise ValueError("无法确认撤销，检查来源任务及授权编号") from None
    return {"status": "revoked"}


def use(source: Path, target: Path, gid: str) -> dict[str, Any]:
    """Return live authorized values separately from the target's own observations."""
    source, target = source.absolute(), target.absolute()
    try:
        approved = _permission(source, gid)
        _require(approved["target"]["path_sha256"] == _digest(str(target)))
        plan, values = _plan(source, target, approved["ttl_seconds"])
        _require(plan == approved)
        fresh = _active(plan)
        _require(bool(fresh))
        name = f"fact-reference-{secrets.token_hex(16)}.json"
        receipt = {"grant_id": gid, "source": plan["source"], "target": plan["target"],
                   "scope_sha256": plan["scope_sha256"], "fields": fresh, "referenced_at": _now().isoformat(),
                   "observed_at": plan["observed_at"], "plan_sha256": _digest(plan)}
        with file_lock(_lock_path(source, gid)):
            _require(_permission(source, gid) == plan)
            checked, _ = _plan(source, target, approved["ttl_seconds"])
            _require(checked == plan and _active(plan) == fresh and _permission(source, gid) == approved)
            _write(receipt, target.parent / "work" / name)
            _require(_active(plan) == fresh)
            return {"status": "referenced", "receipt": name, "observed_at": plan["observed_at"],
                    "values": {k: values[k] for k in fresh}, "needs_collection": sorted(values.keys() - set(fresh))}
    except _ERRORS:
        return {"status": "unavailable"}
