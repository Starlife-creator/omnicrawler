"""Read-only, source-scoped scalar JSON column previews, never a whole-run reprocess."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..core.archived_source import PageMarkdownError, read_archived_source
from ..core.config import AppConfig
from ..core.config_identity import config_identity_digest
from ..core.database_lease import pending_restore_path
from ..core.json_path_syntax import split_path
from ..core.models import FetchResult
from ..extraction.extractors import JSONProcessor, decode_body
from ..pipeline._reprocess_source import latest_source_archives
from ..pipeline._run import _comparison_scope
from ..quality.delivery_privacy import KINDS, DeliveryPrivacy
from ..quality.semantic_changes import stored_record_identity
from ..security.redaction import is_sensitive_query_name
from ..state.migrations import SCHEMA_VERSION
from ..templates.capture import config_digest
from .delivery_views import field_names, load_unique_json
from .page_markdown_delivery import _Snapshot

_PRIVACY = DeliveryPrivacy(enabled=True, kinds=frozenset(KINDS))
_MAX_BYTES = 8 * 1024 * 1024


class _BlockedError(ValueError):
    """Only our own non-sensitive explanations may reach the CLI."""


def _validate_path(path: str) -> None:
    parts = split_path(path)
    if not parts or any(kind not in {"key", "index"} or part == "*" for kind, part in parts):
        raise _BlockedError("只支持单值 JSON 路径，不允许整条记录、通配符或切片")
    if len(path) > 256 or any(not re.fullmatch(r"[\w .-]{1,128}", str(part)) for _, part in parts):
        raise _BlockedError("路径须在 256 字以内，键只允许文字、数字、空格、点号、短横线或下划线")
    if any(is_sensitive_query_name(str(part)) or _private(str(part)) for _, part in parts):
        raise _BlockedError("该路径可能涉及敏感字段，未生成预演")


def _private(name: str) -> bool:
    return _PRIVACY.sensitive_key(name) or _PRIVACY.sanitize({name: "x"}) != {name: "x"}


def _source_path(path: str) -> tuple[str | None, ...]:
    # Match the extractor's actual dictionary/list addressing. A quoted dotted
    # key is one part, not two. A wildcard or slice can cover a concrete index.
    return tuple(None if kind in {"star", "slice"} else str(int(str(part))) if str(part).isdecimal() else str(part)
                 for kind, part in split_path(path))


def _protect_aliases(
    config: AppConfig, fields: dict[str, Any], *requested: str, direct_field: str | None = None,
) -> None:
    """Translate field-level privacy to source coordinates, including fallback paths."""
    targets = [_source_path(path) for path in requested]
    rules = (config.section("outputs").get("privacy") or {}).get("rules", [])
    masked: dict[str, list[tuple[str, ...]]] = {}
    for rule in rules:
        if rule["action"] != "keep":
            first, *rest = rule["path"]
            if (first == direct_field and not rest and first in config.section("updates").get("identity_fields", [])
                    and rule["action"] in {"label", "mask", "alias"}):
                continue  # Caller has already applied this exact key's sharing rule; no exemption for aliases.
            masked.setdefault(first, []).append(tuple(rest))
    for name in fields.keys() | masked.keys():
        entry = fields.get(name, name)
        rule = entry if isinstance(entry, dict) else {"path": entry}
        tails = masked.get(name, [])
        if rule.get("sensitive_type") or _private(name) or is_sensitive_query_name(name):
            tails.append(())
        if not tails:
            continue
        aliases = rule.get("paths")
        sources = aliases if isinstance(aliases, list) and aliases else [rule.get("path", name)]
        for path in sources:
            origin = _source_path(str(path))
            for tail in tails:
                protected = origin if rule.get("all") else (*origin, *tail)
                for target in targets:
                    shared = min(len(target), len(protected))
                    if all(protected[i] is None or protected[i] == target[i] for i in range(shared)):
                        raise _BlockedError("该来源路径受脱敏规则保护，不能借助字段别名预演")


def _other_keys(config: AppConfig) -> tuple[str, ...]:
    extract = config.section("extract")
    return tuple(str(name) for option in ("deduplicate_by", "unique_by") for name in extract.get(option, []))


def _rules(config: AppConfig, field: str, path: str) -> tuple[tuple[str, ...], AppConfig, dict[str, str]]:
    extract = config.section("extract")
    fields = extract.get("fields")
    names = config.section("updates").get("identity_fields")
    if extract.get("mode") != "json" or not isinstance(fields, dict):
        raise _BlockedError("只支持原生 JSON 字段任务")
    if not isinstance(names, list) or not names:
        raise _BlockedError("原任务未显式指定业务主键，不能按行号对齐")
    keys = tuple(field_names(names))
    if not re.fullmatch(r"[\w .-]{1,128}", field):
        raise _BlockedError("目标字段名须是 1–128 字的简单名称")
    if field in (*keys, *_other_keys(config)) or field == "item" or field.startswith("_") or field != field.strip():
        raise _BlockedError("不能改写业务主键、去重键、唯一键或保留字段")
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
    _protect_aliases(config, fields, path, *([paths[field]] if field in paths else []))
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


_VerifiedArchive = tuple[str, FetchResult, list[dict[str, Any]], Path, os.stat_result]


def _source(
    db: sqlite3.Connection, config: AppConfig, run_id: str, record_id: str,
) -> _VerifiedArchive:
    setup = _checkpoint(db, run_id, "setup", "setup")
    identity = setup.get("config_identity_sha256")
    matches = (identity == config_identity_digest(config) if isinstance(identity, str)
               else setup.get("config_sha256") == config_digest(config))
    if not matches or setup.get("comparison_scope") != _comparison_scope(config):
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
    keys: tuple[str, ...], config: AppConfig, field: str, paths: dict[str, str], *, accepted_id: str | None,
) -> list[dict[str, Any]]:
    names = (*keys, field)
    identity = (*keys, *_other_keys(config))
    bound = (*identity, field)
    edits = db.execute(
        "SELECT e.field_name,e.record_id FROM record_edits e JOIN records r ON e.record_id=r.record_id "
        "WHERE r.run_id=? AND r.request_fingerprint=?", (run_id, fingerprint),
    )
    if any(name in identity or (name == field and accepted_id in (None, rid)) for name, rid in edits):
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
        if accepted_id is not None and record_id != accepted_id:
            # Readback only: a sibling price is irrelevant, but a changed or
            # duplicate identity could make this cell's matching ambiguous.
            if _projection(data, identity) != _projection(original, identity):
                raise _BlockedError("同源记录的业务键发生变化")
            continue
        if _projection(data, bound) != _projection(original, bound):
            raise _BlockedError("当前主键或目标列已偏离原始观察")
        review = evidence.get("_review") or {}
        if review.get("reprocess_candidate") or any(edit["field"] in bound for edit in review.get("edits", [])):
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
            "projection": _digest([key, _projection(data, bound), _projection(evidence, bound)]),
            "before_present": field in data, **({"before": _scalar(field, data)} if field in data else {}),
            "after_present": True, "after": proposed[key],
        })
    if (originals and accepted_id is None) or not candidates:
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


def _digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


@contextmanager
def _column_snapshot(config: AppConfig) -> Iterator[sqlite3.Connection]:
    database = config.workspace.resolve() / "state.sqlite3"
    version = _database_version(database)
    if pending_restore_path(database).exists():
        raise _BlockedError("工作区回滚尚未完成")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise _BlockedError("工作区数据库版本不匹配，请先用对应版本的程序核对")
        yield db
    if _database_version(database) != version or pending_restore_path(database).exists():
        raise _BlockedError("预演期间数据库已变化，请等待写入端关闭后重试")


def _checked_preview(
    db: sqlite3.Connection, config: AppConfig, run_id: str, record_id: str, field: str, json_path: str,
    *, readback: bool = False, verified_archive: _VerifiedArchive | None = None,
) -> dict[str, Any]:
    """The same checks on the caller's read snapshot or freshly reserved writer transaction."""
    keys, projected, paths = _rules(config, field, json_path)
    run = db.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
    if not run or run[0] != "succeeded":
        raise _BlockedError("只接受已成功结束的原运行")
    fingerprint, result, observed, source, original = verified_archive or _source(db, config, run_id, record_id)
    candidates = _candidates(db, run_id, fingerprint, result, observed, keys, projected, field, paths,
                             accepted_id=record_id if readback else None)
    digest = result.content_hash
    context = _digest(["column-v1", config_identity_digest(config), run_id, fingerprint, digest, field, json_path])
    for candidate in candidates:
        # Full-row CAS on accept; readback can still verify the target after an unrelated edit.
        candidate["cell_sha256"] = _digest([context, candidate["record_id"], candidate.pop("projection"),
                                             candidate["before_present"], candidate.get("before"), candidate["after"]])
        candidate["confirm_token"] = _digest(["confirm-v1", candidate["base_sha256"], candidate["cell_sha256"]])
    if source.resolve(strict=True) != source or _version(source.stat()) != _version(original):
        raise _BlockedError("预演期间归档已变化，请重新核实原件")
    return {"status": "preview", "run_id": run_id, "field": field, "json_path": json_path,
            "request_fingerprint": fingerprint, "content_sha256": digest, "candidates": candidates}


def preview_column(config: AppConfig, *, run_id: str, record_id: str, field: str, json_path: str) -> dict[str, Any]:
    """Return all or none of one source's candidates without opening a writer or publishing anything."""
    try:
        with _column_snapshot(config) as db:
            return _checked_preview(db, config, run_id, record_id, field, json_path)
    except _BlockedError as exc:
        reason = str(exc)
    except PageMarkdownError as exc:
        reason = str(exc)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        # Decoder/SQLite exceptions may include raw paths, JSON keys or credential-bearing URLs.
        reason = "无法核对原运行、归档路径、摘要或 JSON 字段，请检查原始材料"
    return {"status": "blocked", "reason": reason, "candidates": []}


def preview_selected_missing(config: AppConfig, *, run_id: str, selection: Path) -> dict[str, Any]:
    """Freeze explicit cells; group by archived source and rule, and return only requested cells."""
    with selection.open("rb") as input_file:
        raw = input_file.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise ValueError("选区文件过大")
    manifest = load_unique_json(raw.decode("utf-8-sig"))
    if (not isinstance(manifest, dict) or type(manifest.get("format")) is not int or manifest["format"] != 1
            or set(manifest) != {"format", "cells"} or not isinstance(manifest["cells"], list)
            or not 1 <= len(manifest["cells"]) <= 64):
        raise ValueError("格式 1 选区必须包含 1–64 个明确指定的单元格")
    cells: list[tuple[str, str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in manifest["cells"]:
        if not isinstance(item, dict) or set(item) != {"record_id", "field", "json_path"}:
            raise ValueError("每个单元格都必须指定 record_id、field 和 json_path")
        record_id, field, path = item["record_id"], item["field"], item["json_path"]
        if (not isinstance(record_id, str) or not 1 <= len(record_id) <= 80
                or not isinstance(field, str) or not 1 <= len(field) <= 120
                or not isinstance(path, str) or not 1 <= len(path) <= 512):
            raise ValueError("无效的单元格标识或字段路径")
        if (record_id, field) in seen:
            raise ValueError("同一记录字段不能在选区中重复")
        _validate_path(path)
        seen.add((record_id, field))
        cells.append((record_id, field, path))

    result: dict[tuple[str, str, str], dict[str, Any]] = {}
    grouped: dict[str, dict[tuple[str, str], list[tuple[str, str, str]]]] = {}
    verified_count = 0
    with _column_snapshot(config) as db:
        fingerprints = dict(db.execute(
            "SELECT record_id,request_fingerprint FROM records WHERE run_id=? "
            "AND record_id IN (SELECT value FROM json_each(?))",
            (run_id, json.dumps([record_id for record_id, _, _ in cells])),
        ))
        for cell in cells:
            record_id, field, path = cell
            if record_id not in fingerprints:
                result[cell] = {"state": "not_in_run"}
            else:
                grouped.setdefault(fingerprints[record_id], {}).setdefault((field, path), []).append(cell)
        group_count = sum(len(rules) for rules in grouped.values())
        if group_count > 16:
            raise ValueError("单次选区最多验证 16 组原件和字段规则，请拆分")
        for fingerprint, rules in grouped.items():
            # Hold at most one verified source body. Rules still have independent
            # privacy, identity and CAS checks; only the actual archive read is shared.
            verified = None
            archive_failed = False
            archive_reason = "来源无法核验"
            for (field, path), requested in rules.items():
                try:
                    if not archive_failed and verified is None:
                        _rules(config, field, path)  # Don't open a source solely for an invalid rule.
                        try:
                            verified = _source(db, config, run_id, requested[0][0])
                            if verified[0] != fingerprint:
                                raise _BlockedError("来源与选区不符")
                        except PageMarkdownError as exc:
                            archive_failed = True
                            archive_reason = str(exc)
                        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError,
                                RecursionError, OverflowError, _BlockedError):
                            archive_failed = True
                    if archive_failed:
                        raise _BlockedError(archive_reason)
                    source = _checked_preview(db, config, run_id, requested[0][0], field, path,
                                              verified_archive=verified)
                except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError,
                        RecursionError, OverflowError, _BlockedError):
                    result.update((cell, {"state": "archive_not_verified", "reason": archive_reason}) for cell in requested)
                    continue
                by_id = {item["record_id"]: item for item in source["candidates"]}
                for cell in requested:
                    candidate = by_id.get(cell[0])
                    if candidate is None:
                        result[cell] = {"state": "archive_not_verified"}
                    elif candidate["before_present"]:
                        # A present null, zero, false or empty string is not a missing key.
                        result[cell] = {"state": "already_present"}
                    else:
                        result[cell] = {"state": "ready_for_review", "candidate": candidate}
            if verified is not None and not archive_failed:
                source_path, original = verified[3:]
                try:
                    stable = (source_path.resolve(strict=True) == source_path
                              and _version(source_path.stat()) == _version(original))
                except (OSError, RuntimeError):
                    stable = False
                if stable:
                    verified_count += 1
                else:
                    for requested in rules.values():
                        result.update((cell, {"state": "archive_not_verified",
                                               "reason": "归档在预演期间已变化，请重新核对原件"}) for cell in requested)
    details = [
        {"record_id": cell[0], "field": cell[1], "json_path": cell[2], **result[cell]} for cell in cells
    ]
    return {
        "status": "selection_preview", "run_id": run_id,
        "selection_sha256": _digest(["selection-v1", run_id, cells, details]),
        "source_rule_groups": group_count, "verified_source_archives": verified_count,
        "network_requests": 0, "applied": False, "cells": details,
    }
