"""Backfill one new column from verified archives and scoped online pages."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from ..core.config import AppConfig
from ..core.database_lease import pending_restore_path
from ..core.utils import utcnow
from ..pipeline._reprocess_source import latest_source_archives
from ..templates.capture import config_digest
from .column_preview import (
    _BlockedError,
    _checked_preview,
    _column_snapshot,
    _database_version,
    _digest,
    _identity,
    _rules,
)

_FORMAT = "column-backfill-v1"
_INTERNAL_ERRORS = (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, OverflowError)


class _ArchiveQuery:
    """Minimal ArchiveQuery adapter over the existing read-only snapshot."""

    def __init__(self, db: sqlite3.Connection) -> None:
        self.db = db

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        cursor = self.db.execute(sql, params)
        names = [item[0] for item in cursor.description] if cursor.description else []
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def _usable_archive(row: dict[str, Any] | None) -> bool:
    return (row is not None and bool(row.get("raw_path"))
            and isinstance(row.get("status_code"), int) and 200 <= row["status_code"] < 300
            and row.get("content_type") == "application/json")


def _archive_readable(config: AppConfig, row: dict[str, Any] | None) -> bool:
    """A database raw_path is not proof: the body must still be the verified workspace object."""
    if not _usable_archive(row):
        return False
    assert row is not None
    raw_path = row.get("raw_path")
    fingerprint = row.get("request_fingerprint")
    digest = row.get("content_sha256")
    size = row.get("size_bytes")
    if (not isinstance(raw_path, str) or not isinstance(fingerprint, str) or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", fingerprint) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or type(size) is not int or size <= 0):
        return False
    workspace = config.workspace.resolve()
    local = config.section("storage").get("objects", {}).get("local_directory", ".")
    root = (workspace / str(local) / "raw").resolve()
    path = Path(raw_path)
    if (path.parent != root or path.stem != f"{fingerprint}_{digest[:12]}"
            or path.suffix.lower() != ".json" or path.is_symlink()
            or getattr(path, "is_junction", lambda: False)() or not path.is_file()):
        return False
    try:
        if path.stat().st_size != size:
            return False
        hasher = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                hasher.update(chunk)
    except OSError:
        return False
    return hasher.hexdigest() == digest


def _host_allowed(host: str, patterns: list[Any]) -> bool:
    for item in patterns:
        text = str(item).strip().lower().lstrip(".")
        if text in ("", "*") or host == text or host.endswith("." + text):
            return True
    return False


def _url_allowed(config: AppConfig, url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in {str(item) for item in config.section("egress").get("allowed_schemes", [])}:
        return False
    if not host:
        return False
    crawl_allowed = list(config.section("crawl").get("allow_domains") or [])
    egress_allowed = list(config.section("egress").get("allowed_domains") or [])
    if crawl_allowed and not _host_allowed(host, crawl_allowed):
        return False
    if egress_allowed and not _host_allowed(host, egress_allowed):
        return False
    ports = config.section("egress").get("allowed_ports") or []
    if ports:
        try:
            port = parts.port or (443 if parts.scheme == "https" else 80)
            if port not in {int(item) for item in ports}:
                return False
        except (TypeError, ValueError):
            return False
    return True


def _ensure_run(db: sqlite3.Connection, config: AppConfig, run_id: str) -> None:
    row = db.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if row is None or row[0] != "succeeded":
        raise _BlockedError("只接受已成功结束的原运行")
    setup = db.execute(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='setup' "
        "AND idempotency_key='setup' AND status='succeeded'", (run_id,),
    ).fetchone()
    try:
        digest = json.loads(setup[0]).get("config_sha256") if setup else None
    except (TypeError, ValueError):
        digest = None
    if digest != config_digest(config):
        raise _BlockedError("当前配置与原运行不符，请使用原任务文件")


def _target_absent(db: sqlite3.Connection, run_id: str, field: str) -> None:
    path = '$."' + field + '"'
    if db.execute("SELECT 1 FROM records WHERE run_id=? AND json_type(data_json, ?) IS NOT NULL LIMIT 1",
                  (run_id, path)).fetchone():
        raise _BlockedError("目标列已存在，不覆盖已有列")


def _manual_records(db: sqlite3.Connection, run_id: str, keys: tuple[str, ...], field: str) -> set[str]:
    guarded = set(keys) | {field}
    manual: set[str] = set()
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='record_edits'").fetchone():
        placeholders = ",".join("?" for _ in guarded)
        rows = db.execute(
            f"SELECT DISTINCT e.record_id FROM record_edits e JOIN records r ON e.record_id=r.record_id "
            f"WHERE r.run_id=? AND e.field_name IN ({placeholders})", (run_id, *sorted(guarded)),
        ).fetchall()
        manual.update(str(row[0]) for row in rows)
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='column_revisions'").fetchone():
        placeholders = ",".join("?" for _ in guarded)
        rows = db.execute(
            f"SELECT DISTINCT record_id FROM column_revisions WHERE run_id=? AND field_name IN ({placeholders})",
            (run_id, *sorted(guarded)),
        ).fetchall()
        manual.update(str(row[0]) for row in rows)
    return manual


def _group_records(db: sqlite3.Connection, run_id: str) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record_id, fingerprint, data_json, source_url in db.execute(
            "SELECT record_id, request_fingerprint, data_json, source_url FROM records WHERE run_id=? ORDER BY rowid",
            (run_id,)):
        data = json.loads(data_json)
        if not isinstance(data, dict) or not isinstance(source_url, str):
            raise _BlockedError("原记录结构无效")
        groups[str(fingerprint)].append({"record_id": str(record_id), "data": data, "url": source_url})
    return groups


def _classify(config: AppConfig, policy: AppConfig, db: sqlite3.Connection, run_id: str) -> tuple[
        dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, dict[str, Any]]]:
    groups = _group_records(db, run_id)
    archives = {str(row["request_fingerprint"]): row for row in latest_source_archives(
        _ArchiveQuery(db), run_id, record_sources_only=True, limit=-1)}
    classes: dict[str, dict[str, Any]] = {}
    for fingerprint, items in groups.items():
        row = archives.get(fingerprint)
        if _archive_readable(config, row):
            assert row is not None
            classes[fingerprint] = {"kind": "archive", "url": str(row.get("url") or items[0]["url"])}
        else:
            url = items[0]["url"]
            kind = "fetch" if _url_allowed(policy, url) else "forbidden"
            classes[fingerprint] = {"kind": kind, "url": url}
    return classes, groups, archives


def _counts(classes: dict[str, dict[str, Any]], groups: dict[str, list[dict[str, Any]]]) -> dict[str, int]:
    counts = {"total": len(groups), "archive": 0, "fetch": 0, "forbidden": 0}
    for entry in classes.values():
        counts[entry["kind"]] += 1
    return counts


def column_backfill_plan(
    config: AppConfig, *, run_id: str, field: str, json_path: str,
    policy_config: AppConfig | None = None,
) -> dict[str, Any]:
    """Read-only source accounting for adding one new JSON column."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("需要已成功运行的 run_id")
    policy = policy_config or config
    with _column_snapshot(config) as db:
        _ensure_run(db, config, run_id)
        keys, _projected, _paths = _rules(config, field, json_path)
        _target_absent(db, run_id, field)
        classes, groups, _archives = _classify(config, policy, db, run_id)
        manual = _manual_records(db, run_id, keys, field)
    counts = _counts(classes, groups)
    per_source = {"archive": 0, "fetch": 0, "forbidden": 0}
    for fingerprint, entry in classes.items():
        per_source[entry["kind"]] += len(groups[fingerprint])
    return {
        "format": "column-backfill-plan-v1", "run_id": run_id, "field": field, "json_path": json_path,
        "keys": list(keys), "sources": counts, "records_by_class": per_source,
        "records_total": sum(len(items) for items in groups.values()),
        "manual_override_records": len(manual),
        "fetch_fingerprints": sorted(fp for fp, entry in classes.items() if entry["kind"] == "fetch"),
        "forbidden_fingerprints": sorted(fp for fp, entry in classes.items() if entry["kind"] == "forbidden"),
        "network_requests": 0, "writes": 0,
    }


def _field_dir(workspace: Path, field: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", field).strip("_")[:48] or "column"
    suffix = hashlib.sha256(field.encode("utf-8")).hexdigest()[:8]
    return workspace / "column_patches" / f"{safe}-{suffix}"


def _request_key(config: AppConfig, policy: AppConfig, run_id: str, field: str, json_path: str) -> str:
    return _digest({"run_id": run_id, "field": field, "json_path": json_path,
                    "config_sha256": config_digest(config), "policy_sha256": config_digest(policy)})


def _existing_patch(field_dir: Path, request_key: str) -> tuple[dict[str, Any], Path] | None:
    if not field_dir.is_dir():
        return None
    for path in sorted(field_dir.glob("v*")):
        summary_path = path / "summary.json"
        if not path.name.endswith("-" + request_key[:12]):
            continue
        try:
            if path.is_symlink() or summary_path.is_symlink() or not summary_path.is_file():
                raise ValueError
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            if (not isinstance(summary, dict) or summary.get("request_key") != request_key
                    or summary.get("status") not in ("complete", "partial")):
                raise ValueError
        except (OSError, ValueError) as exc:
            raise _BlockedError("补列摘要缺失或不一致，请核对旧补丁") from exc
        return summary, path
    return None


def _check_patch(path: Path, summary: dict[str, Any], raw: bytes, manual: set[str]) -> None:
    try:
        if (path.is_symlink() or path.parent.is_symlink() or (path / "summary.json").is_symlink()
                or summary["format"] != _FORMAT or summary["old_delivery_sha256"] != hashlib.sha256(raw).hexdigest()):
            raise ValueError
        for name, digest in (("records.jsonl", summary["records_sha256"]),
                             ("entries.jsonl", summary["entries"]["sha256"])):
            file = path / name
            if file.is_symlink() or not file.is_file():
                raise ValueError
            data = file.read_bytes()
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError
            if name == "entries.jsonl":
                overrides = {entry["record_id"] for line in data.splitlines()
                             if "manual_override" in (entry := json.loads(line)).get("reasons", [])}
                if overrides != manual:
                    raise ValueError
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        raise _BlockedError("补列文件不完整或交付、人工修订已变化，不能复用旧补丁") from exc


def _read_delivery(config: AppConfig, run_id: str) -> tuple[bytes, dict[str, int]]:
    path = config.workspace / "output" / "records.jsonl"
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise _BlockedError("缺少当前交付文件，不能生成旧列不变的补列快照") from exc
    indexes: dict[str, int] = {}
    for index, line in enumerate(raw.splitlines(keepends=True)):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except (TypeError, ValueError) as exc:
            raise _BlockedError("当前交付文件不是有效 JSONL") from exc
        record_id = payload.get("record_id") if isinstance(payload, dict) else None
        if not isinstance(record_id, str) or not record_id:
            raise _BlockedError("当前交付记录缺少稳定 record_id")
        if record_id in indexes:
            raise _BlockedError("当前交付记录存在重复 record_id")
        indexes[record_id] = index
    return raw, indexes


def _scoped_fetch(policy: AppConfig, projected: AppConfig, urls: list[str]) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str], int]:
    """Fetch exactly the allowed URLs in a disposable scoped run, then discard its workspace."""
    from .application_service import ApplicationService

    raw = yaml.safe_load(Path(policy.path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or (raw.get("source") or {}).get("kind") != "rest":
        raise _BlockedError("在线补列仅支持 REST 任务来源")
    hosts = {urlsplit(url).hostname or "" for url in urls}
    http = dict(raw.get("http") or {})
    margin = len(hosts) if http.get("respect_robots", True) else 0
    needed = len(urls) + margin
    egress = dict(policy.section("egress") or {})
    current = egress.get("maximum_requests")
    if isinstance(current, int) and current > 0 and current < needed:
        raise _BlockedError("当前出网预算不足以完成仅缺失来源的补取")
    egress["maximum_requests"] = needed
    crawl = dict(raw.get("crawl") or {})
    crawl.update({"same_host": False, "max_depth": 0, "max_pages": len(urls), "concurrency": max(1, min(int(crawl.get("concurrency") or 1), len(urls)))})
    config_raw: dict[str, Any] = {
        "project": {"name": f"{projected.section('project').get('name', 'backfill')}-column-backfill",
                    "task_id": f"{projected.section('project').get('task_id') or projected.section('project').get('name', 'backfill')}-column-backfill",
                    "root": None, "workspace": None},
        "source": {"kind": "rest", "seeds": list(urls)}, "http": http, "egress": egress, "crawl": crawl,
        "extract": projected.section("extract"), "updates": {"enabled": False},
        "quality": {"normalize": {"enabled": False}}, "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    records: dict[str, list[dict[str, Any]]] = {}
    observed: dict[str, str] = {}
    business = 0
    tmp = Path(tempfile.mkdtemp(prefix="column-backfill-fetch-", dir=str(policy.workspace)))
    try:
        config_raw["project"]["root"] = str(tmp)
        config_raw["project"]["workspace"] = str(tmp / "work")
        path = tmp / "task.json"
        path.write_text(json.dumps(config_raw, ensure_ascii=False), encoding="utf-8")
        result = ApplicationService(path).run()
        run_id = result.get("run_id")
        if not run_id:
            return records, observed, business
        database = tmp / "work" / "state.sqlite3"
        if not database.is_file():
            return records, observed, business
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT source_url, data_json, evidence_json FROM records WHERE run_id=?", (run_id,)).fetchall()
            responses = db.execute("SELECT url, status_code, fetched_at FROM responses WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        for url, status_code, fetched_at in responses:
            if urlsplit(str(url)).path != "/robots.txt":
                business += 1
            if isinstance(status_code, int) and 200 <= status_code < 300:
                observed[str(url)] = str(fetched_at)
        for url, _data_json, evidence_json in rows:
            data = json.loads(_data_json)
            evidence = json.loads(evidence_json)
            if not isinstance(data, dict):
                continue
            records.setdefault(str(url), []).append({"data": data, "evidence": evidence if isinstance(evidence, dict) else {}})
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RuntimeError) as _exc:
        return {}, {}, 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return records, observed, business


def column_backfill(
    config: AppConfig, *, run_id: str, field: str, json_path: str,
    policy_config: AppConfig | None = None,
) -> dict[str, Any]:
    """Backfill one absent column into an immutable patch and a derived snapshot."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("需要已成功运行的 run_id")
    policy = policy_config or config
    request_key = _request_key(config, policy, run_id, field, json_path)
    field_dir = _field_dir(config.workspace, field)
    database = config.workspace.resolve() / "state.sqlite3"
    version_before = _database_version(database)
    with _column_snapshot(config) as db:
        _ensure_run(db, config, run_id)
        keys, projected, _paths = _rules(config, field, json_path)
        _target_absent(db, run_id, field)
        manual = _manual_records(db, run_id, keys, field)
        raw_delivery, delivery_index = _read_delivery(config, run_id)
        reuse = _existing_patch(field_dir, request_key)
        if reuse is not None:
            summary, path = reuse
            _check_patch(path, summary, raw_delivery, manual)
            if _read_delivery(config, run_id)[0] != raw_delivery:
                raise _BlockedError("补列期间交付已变化，请重新核对")
            return {**summary, "status": "reused", "reused": True, "network_requests": 0,
                    "patch": path.relative_to(config.workspace).as_posix()}
        classes, groups, archives = _classify(config, policy, db, run_id)
        entries: list[dict[str, Any]] = []
        pending_reasons: dict[str, int] = defaultdict(int)
        filled_by_fp: set[str] = set()
        def pending(record_id: str, fp: str, reason: str, details: dict[str, Any] | None = None) -> None:
            pending_reasons[reason] += 1
            entries.append({"record_id": record_id, "request_fingerprint": fp, "state": "pending", "reasons": [reason], **(details or {})})
        def filled(record_id: str, fp: str, value: Any, origin: str, details: dict[str, Any]) -> None:
            state = "null" if value is None else "value"
            entries.append({"record_id": record_id, "request_fingerprint": fp, "state": "filled", "origin": origin,
                            "value_state": state, "value": value, **details})
        # Replay archived sources by source group, never by row order.
        for fp, items in groups.items():
            entry = classes[fp]
            if entry["kind"] != "archive":
                continue
            candidates: dict[str, dict[str, Any]] = {}
            try:
                report = _checked_preview(db, config, run_id, items[0]["record_id"], field, json_path)
                if report.get("request_fingerprint") != fp:
                    raise _BlockedError("归档来源与记录分组不符")
                candidates = {str(item["record_id"]): item for item in report.get("candidates", []) if isinstance(item, dict)}
                archive_sha = (archives.get(fp) or {}).get("content_sha256")
            except _INTERNAL_ERRORS + (_BlockedError,):
                candidates = {}
                archive_sha = None
            for item in items:
                rid = item["record_id"]
                if rid in manual:
                    pending(rid, fp, "manual_override")
                    continue
                if rid not in delivery_index:
                    pending(rid, fp, "record_missing_from_delivery")
                    continue
                candidate = candidates.get(rid)
                if candidate is None:
                    pending(rid, fp, "archive_not_verifiable")
                    continue
                if candidate.get("before_present"):
                    pending(rid, fp, "target_column_already_present")
                    continue
                try:
                    _identity(item["data"], keys)
                except _INTERNAL_ERRORS + (_BlockedError,):
                    pending(rid, fp, "identity_unavailable")
                    continue
                filled_by_fp.add(fp)
                filled(rid, fp, candidate.get("after"), "archive",
                       {"base_sha256": candidate.get("base_sha256"), "cell_sha256": candidate.get("cell_sha256"),
                        "archive_sha256": archive_sha})
        # Fetch only allowed sources with no usable archive, using a scoped seed-only task.
        fetch_urls: list[str] = []
        fetch_groups: dict[str, list[tuple[str, list[dict[str, Any]]]]] = defaultdict(list)
        for fp, entry in classes.items():
            if entry["kind"] == "fetch":
                fetch_urls.append(entry["url"])
                fetch_groups[entry["url"]].append((fp, groups[fp]))
        online_records: dict[str, list[dict[str, Any]]] = {}
        online_observed: dict[str, str] = {}
        business_requests = 0
        if fetch_urls:
            try:
                online_records, online_observed, business_requests = _scoped_fetch(policy, projected, sorted(set(fetch_urls)))
            except _INTERNAL_ERRORS + (_BlockedError,):
                online_records, online_observed, business_requests = {}, {}, 0
        for url in sorted(set(fetch_urls)):
            fetched_by_key: dict[str, dict[str, Any]] = {}
            ambiguous = False
            for page in online_records.get(url, []):
                data = page["data"]
                try:
                    key = _identity(data, keys)
                except _INTERNAL_ERRORS + (_BlockedError,):
                    ambiguous = True
                    continue
                if key in fetched_by_key:
                    ambiguous = True
                else:
                    fetched_by_key[key] = page
            for fp, items in fetch_groups[url]:
                for item in items:
                    rid = item["record_id"]
                    if rid in manual:
                        pending(rid, fp, "manual_override")
                        continue
                    if rid not in delivery_index:
                        pending(rid, fp, "record_missing_from_delivery")
                        continue
                    if ambiguous:
                        pending(rid, fp, "online_page_identity_ambiguous")
                        continue
                    try:
                        key = _identity(item["data"], keys)
                    except _INTERNAL_ERRORS + (_BlockedError,):
                        pending(rid, fp, "identity_unavailable")
                        continue
                    matched_page = fetched_by_key.get(key)
                    if matched_page is None:
                        pending(rid, fp, "entity_missing_in_online_page")
                        continue
                    proof = matched_page.get("evidence", {}).get(field, {}) if isinstance(matched_page.get("evidence"), dict) else {}
                    if field not in matched_page["data"] or proof.get("matches") != 1:
                        pending(rid, fp, "field_missing_or_unverified_in_online_page")
                        continue
                    filled_by_fp.add(fp)
                    filled(rid, fp, matched_page["data"][field], "online", {"observed_at": online_observed.get(url)})
        for fp, entry in classes.items():
            if entry["kind"] != "forbidden":
                continue
            for item in groups[fp]:
                rid = item["record_id"]
                pending(rid, fp, "manual_override" if rid in manual else "source_not_authorized")
        entries.sort(key=lambda item: item["record_id"])
        total = len(entries)
        filled_count = sum(1 for item in entries if item["state"] == "filled")
        pending_count = total - filled_count
        null_count = sum(1 for item in entries if item["state"] == "filled" and item["value_state"] == "null")
        # Build the new snapshot from the current delivery; pending lines stay byte-identical.
        index_by_id = {item["record_id"]: item for item in entries}
        output_lines: list[bytes] = []
        raw_lines = raw_delivery.splitlines(keepends=True)
        for line in raw_lines:
            if not line.strip():
                output_lines.append(line)
                continue
            payload = json.loads(line)
            rid = payload.get("record_id") if isinstance(payload, dict) else None
            patched = index_by_id.get(rid) if isinstance(rid, str) else None
            if patched is None or patched["state"] != "filled":
                output_lines.append(line)
                continue
            data = payload.get("data")
            if not isinstance(data, dict):
                raise _BlockedError("当前交付记录没有对象型 data，不能派生补列快照")
            data[field] = patched.get("value")
            evidence = payload.get("evidence")
            if isinstance(evidence, dict):
                evidence[field] = {"matches": 1, "path": json_path, "raw_value": patched.get("value"),
                                   "clean_value": patched.get("value"), "source_kind": patched["origin"],
                                   "request_fingerprint": patched["request_fingerprint"], "observed_at": patched.get("observed_at")}
            output_lines.append((json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8"))
        new_records = b"".join(output_lines)
    # Versioned immutable patch storage, written only after all reads/validation completed.
    field_dir.mkdir(parents=True, exist_ok=True)
    previous_versions = [int(path.name[1:].split("-", 1)[0]) for path in field_dir.glob("v*")
                         if path.is_dir() and re.match(r"v\d+-", path.name) and (path / "summary.json").is_file()
                         and json.loads((path / "summary.json").read_text(encoding="utf-8")).get("run_id") == run_id
                         and json.loads((path / "summary.json").read_text(encoding="utf-8")).get("field") == field]
    version = max(previous_versions, default=0) + 1
    final_dir = field_dir / f"v{version:04d}-{request_key[:12]}"
    temp_dir = Path(tempfile.mkdtemp(prefix=".tmp-", dir=str(field_dir)))
    moved = False
    try:
        entries_bytes = b"".join((json.dumps(item, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8") for item in entries)
        (temp_dir / "entries.jsonl").write_bytes(entries_bytes)
        (temp_dir / "records.jsonl").write_bytes(new_records)
        rules = list(keys)
        summary = {
            "format": _FORMAT, "status": "complete" if pending_count == 0 else "partial", "run_id": run_id,
            "field": field, "json_path": json_path, "keys": rules, "version": version,
            "request_key": request_key, "created_at": utcnow(), "reused": False,
            "rule": {"json_path": json_path, "keys": rules, "config_sha256": config_digest(config),
                     "policy_sha256": config_digest(policy)},
            "sources": _counts(classes, groups), "replayed_sources": len(filled_by_fp),
            "fetch": {"sources": len(set(fetch_urls)), "business_requests": business_requests},
            "records": {"total": total, "filled": filled_count, "pending": pending_count,
                        "value_null": null_count, "manual_override": len(manual)},
            "pending_reasons": dict(sorted(pending_reasons.items())),
            "old_delivery_sha256": hashlib.sha256(raw_delivery).hexdigest(),
            "records_sha256": hashlib.sha256(new_records).hexdigest(),
            "entries": {"path": "entries.jsonl", "sha256": hashlib.sha256(entries_bytes).hexdigest(), "count": total},
            "network_requests": business_requests,
        }
        (temp_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if (_read_delivery(config, run_id)[0] != raw_delivery
                or _database_version(database) != version_before or pending_restore_path(database).exists()):
            raise _BlockedError("补列期间原工作区已变化，请重新核对")
        os.replace(temp_dir, final_dir)
        moved = True
    finally:
        if not moved:
            shutil.rmtree(temp_dir, ignore_errors=True)
    return {**summary, "reused": False, "patch": final_dir.relative_to(config.workspace).as_posix()}

