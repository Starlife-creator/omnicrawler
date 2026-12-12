"""Read-only, source-scoped scalar JSON column previews, never a whole-run reprocess."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..core.json_path_syntax import split_path
from ..core.models import FetchResult
from ..extraction.extractors import JSONProcessor, decode_body
from ..pipeline._reprocess_source import latest_source_archives
from ..pipeline._run import _comparison_scope
from ..quality.delivery_privacy import KINDS, DeliveryPrivacy
from ..quality.semantic_changes import stored_record_identity
from ..security.redaction import is_sensitive_query_name
from ..templates.capture import config_digest
from .delivery_views import field_names, load_unique_json
from .page_markdown_delivery import _Snapshot, read_archived_source

_PRIVACY = DeliveryPrivacy(enabled=True, kinds=frozenset(KINDS))
_MAX_BYTES = 8 * 1024 * 1024


class _BlockedError(ValueError):
    """Only our own non-sensitive explanations may reach the CLI."""


def _validate_path(path: str) -> None:
    parts = split_path(path)
    if not parts or any(kind not in {"key", "index"} or part == "*" for kind, part in parts):
        raise _BlockedError("只支持单值 JSON 路径，不允许整条记录、通配符或切片")
    if any(is_sensitive_query_name(str(part)) or _private(str(part)) for _, part in parts):
        raise _BlockedError("该路径可能涉及敏感字段，未生成预演")


def _private(name: str) -> bool:
    return _PRIVACY.sensitive_key(name) or _PRIVACY.sanitize({name: "x"}) != {name: "x"}


def _rules(config: AppConfig, field: str, path: str) -> tuple[tuple[str, ...], AppConfig, dict[str, str]]:
    extract = config.section("extract")
    fields = extract.get("fields")
    names = config.section("updates").get("identity_fields")
    if extract.get("mode") != "json" or not isinstance(fields, dict):
        raise _BlockedError("只支持原生 JSON 字段任务")
    if not isinstance(names, list) or not names:
        raise _BlockedError("原任务未显式指定业务主键，不能按行号对齐")
    keys = tuple(field_names(names))
    field_names([field])
    if field in keys or field == "item" or field.startswith("_") or field != field.strip():
        raise _BlockedError("不能改写主键或保留字段")
    if _private(field) or is_sensitive_query_name(field):
        raise _BlockedError("不预演敏感字段")
    _validate_path(path)
    paths: dict[str, str] = {}
    for name in (*keys, field):
        if name not in fields and name == field:
            continue
        if name not in fields or name == "item" or name.startswith("_"):
            raise _BlockedError("原任务的主键必须是明确提取的字段")
        rule = fields[name]
        if isinstance(rule, dict):
            if rule.get("all") or rule.get("paths") or rule.get("sensitive_type"):
                raise _BlockedError("原字段不是普通单路径标量")
            rule = rule.get("path", name)
        _validate_path(str(rule))
        paths[name] = str(rule)
    if any(rule.get("path") == [field] and rule.get("action") != "keep"
           for rule in (config.section("outputs").get("privacy") or {}).get("rules", [])):
        raise _BlockedError("原列有交付脱敏要求，不输出原值")
    projected = {name: fields[name] for name in keys}
    projected[field] = {"path": path}
    return keys, replace(config, raw={**config.raw, "extract": {**extract, "fields": projected}}), paths


def _checkpoint(db: sqlite3.Connection, run_id: str, stage: str, key: str) -> dict[str, Any]:
    row = db.execute(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage=? AND idempotency_key=? "
        "AND status='succeeded'", (run_id, stage, key),
    ).fetchone()
    if not row:
        raise _BlockedError("缺少原运行的有效观察回执")
    payload = load_unique_json(row[0])
    if not isinstance(payload, dict):
        raise _BlockedError("原运行的回执结构无效")
    return payload


def _source(
    db: sqlite3.Connection, config: AppConfig, run_id: str, record_id: str,
) -> tuple[str, FetchResult, list[dict[str, Any]], Path, os.stat_result]:
    setup = _checkpoint(db, run_id, "setup", "setup")
    if setup.get("config_sha256") != config_digest(config) or setup.get("comparison_scope") != _comparison_scope(config):
        raise _BlockedError("当前配置与原运行不符，请使用原任务文件")
    rows = latest_source_archives(_Snapshot(db), run_id, record_sources_only=True, record_id=record_id)
    if len(rows) != 1:
        raise _BlockedError("记录不属于该运行，或没有唯一来源归档")
    row = rows[0]
    if not row["status_code"] or not 200 <= row["status_code"] < 300 or row["content_type"] != "application/json":
        raise _BlockedError("该来源没有可用的原生 JSON 归档")
    fingerprint = row["request_fingerprint"]
    observation = _checkpoint(db, run_id, "record_observation", fingerprint)
    if (observation.get("content_sha256") != row["content_sha256"]
            or observation.get("final_url") != row["final_url"] or not isinstance(observation.get("records"), list)):
        raise _BlockedError("原始观察与响应版本不一致")
    workspace = config.workspace.resolve()
    root = workspace / config.section("storage").get("objects", {}).get("local_directory", ".") / "raw"
    budget = min(int(config.section("http")["max_response_bytes"]), _MAX_BYTES)
    result, original = read_archived_source(root, workspace, row, budget, label="JSON", suffixes={".json"})
    return fingerprint, result, observation["records"], Path(row["raw_path"]), original


def _identity(data: dict[str, Any], keys: tuple[str, ...]) -> str:
    for name in keys:
        value = data.get(name)
        if not isinstance(value, (str, int, float)) or not str(value).strip():
            raise _BlockedError("该来源的业务主键不完整或非标量")
    return stored_record_identity(data, identity_fields=keys)


def _projection(data: dict[str, Any], names: tuple[str, ...]) -> str:
    # Do not collapse missing/null or true/1 when checking the actual observed values.
    return json.dumps({key: data[key] for key in names if key in data}, allow_nan=False, sort_keys=True)


def _scalar(field: str, data: dict[str, Any]) -> Any:
    value = data[field]
    if (isinstance(value, (dict, list)) or len(json.dumps(value, allow_nan=False)) > 64 * 1024
            or _PRIVACY.sanitize({field: value}) != {field: value}):
        raise _BlockedError("候选包含非标量、超长或敏感内容")
    return value


def _candidates(
    db: sqlite3.Connection, run_id: str, fingerprint: str, result: FetchResult, observed: list[dict[str, Any]],
    keys: tuple[str, ...], config: AppConfig, field: str, paths: dict[str, str],
) -> list[dict[str, Any]]:
    names = (*keys, field)
    edits = db.execute(
        "SELECT e.field_name FROM record_edits e JOIN records r ON e.record_id=r.record_id "
        "WHERE r.run_id=? AND r.request_fingerprint=?", (run_id, fingerprint),
    )
    if any(row[0] in names for row in edits):
        raise _BlockedError("同源记录的主键或目标列已有人工修改")
    originals: dict[str, dict[str, Any]] = {}
    for row in observed:
        if row["record_type"] != "json_item" or row["source_url"] != result.final_url:
            raise _BlockedError("同源观察包含非原生 JSON 记录")
        key = _identity(row["data"], keys)
        if key in originals:
            raise _BlockedError("原始观察有重复业务主键，不能自动归并")
        originals[key] = row["data"]

    # Reject repeated JSON object members before the native decoder could silently keep only the last.
    load_unique_json(decode_body(result))
    proposed: dict[str, Any] = {}
    for item in JSONProcessor(config).process(result).records:
        key = _identity(item.data, keys)
        if key in proposed or key not in originals or _projection(item.data, keys) != _projection(originals[key], keys):
            raise _BlockedError("归档与原始观察的业务主键不唯一或已变化")
        if any(name not in item.data or item.evidence[name]["matches"] != 1 for name in names):
            raise _BlockedError("归档中的主键或目标路径未逐行唯一命中")
        proposed[key] = _scalar(field, item.data)
    if proposed.keys() != originals.keys():
        raise _BlockedError("归档没有完整覆盖原始观察")

    candidates = []
    records = db.execute(
        "SELECT record_id,record_type,source_url,data_json,evidence_json FROM records "
        "WHERE run_id=? AND request_fingerprint=? ORDER BY record_id", (run_id, fingerprint),
    )
    for record_id, kind, url, raw_data, raw_evidence in records:
        data, evidence = load_unique_json(raw_data), load_unique_json(raw_evidence)
        key = _identity(data, keys)
        original = originals.pop(key, None)
        if kind != "json_item" or url != result.final_url or original is None:
            raise _BlockedError("当前记录与原始观察不是一一对应")
        if _projection(data, names) != _projection(original, names):
            raise _BlockedError("当前主键或目标列已偏离原始观察")
        review = evidence.get("_review") or {}
        if review.get("reprocess_candidate") or any(edit["field"] in names for edit in review.get("edits", [])):
            raise _BlockedError("已有人工修改或未决的重提取复核")
        for name in names:
            if name not in paths:
                if name in data or name in evidence:
                    raise _BlockedError("新列与已有记录或证据重名")
                continue
            proof = evidence[name]
            if (proof["source_url"] != url or proof["path"] != paths[name] or proof["matches"] != int(name in data)
                    or (name in data and (type(proof["clean_value"]) is not type(data[name])
                                         or proof["clean_value"] != data[name]))):
                raise _BlockedError("主键或目标列与原证据不一致")
        version = json.dumps([run_id, fingerprint, record_id, raw_data, raw_evidence]).encode()
        candidates.append({
            "record_id": record_id, "base_sha256": hashlib.sha256(version).hexdigest(),
            "before_present": field in data, **({"before": _scalar(field, data)} if field in data else {}),
            "after_present": True, "after": proposed[key],
        })
    if originals or not candidates:
        raise _BlockedError("本次保存的记录未完整覆盖该来源")
    return candidates


def _version(state: os.stat_result) -> tuple[int, int, int, int]:
    # Windows fstat and Path.stat may report different ctime for one unchanged object.
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns


def _database_version(database: Path) -> tuple[int, int, int, int]:
    # SQLite's plain mode=ro still creates WAL and SHM siblings on a closed WAL database.
    # immutable=1 ignores a live WAL, so never use it with outstanding journals.
    for suffix in ("-wal", "-journal"):
        sidecar = database.with_name(database.name + suffix)
        if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_size):
            raise _BlockedError("工作区仍有未合并的数据库日志，请等待写入端关闭后再预演")
    if database.resolve(strict=True) != database or not database.is_file():
        raise _BlockedError("原工作区数据库路径无效")
    return _version(database.stat())


def preview_column(config: AppConfig, *, run_id: str, record_id: str, field: str, json_path: str) -> dict[str, Any]:
    """Return all or none of one source's candidates without opening a writer or publishing anything."""
    try:
        keys, projected, paths = _rules(config, field, json_path)
        database = config.workspace.resolve() / "state.sqlite3"
        version = _database_version(database)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            db.execute("BEGIN")
            if db.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone() != ("succeeded",):
                raise _BlockedError("只接受已成功结束的原运行")
            fingerprint, result, observed, source, original = _source(db, config, run_id, record_id)
            candidates = _candidates(db, run_id, fingerprint, result, observed, keys, projected, field, paths)
        if source.resolve(strict=True) != source or _version(source.stat()) != _version(original):
            raise _BlockedError("预演期间归档已变化，请重新核实原件")
        if _database_version(database) != version:
            raise _BlockedError("预演期间数据库已变化，请等待写入端关闭后重试")
        return {"status": "preview", "run_id": run_id, "field": field, "json_path": json_path,
                "request_fingerprint": fingerprint, "content_sha256": result.content_hash, "candidates": candidates}
    except _BlockedError as exc:
        reason = str(exc)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        # Decoder/SQLite exceptions may include raw paths, JSON keys or credential-bearing URLs.
        reason = "无法核对原运行、归档路径、摘要或 JSON 字段，请检查原始材料"
    return {"status": "blocked", "reason": reason, "candidates": []}
