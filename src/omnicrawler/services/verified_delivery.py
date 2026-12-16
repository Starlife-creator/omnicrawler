"""Read a bounded default delivery through the existing SQLite authority.

This is a read-side snapshot, not a new publication or a recovery action.
The rolling files alone are never evidence that a run was delivered.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any

_MAX_METADATA = 2 * 1024 * 1024
_MAX_TOTAL = 64 * 1024 * 1024
_MAX_RECORD_FILE = 8 * 1024 * 1024
_MAX_PRODUCTS = 32
_MAX_OUTPUT_ENTRIES = 128
_MAX_ACTIVE_BACKUPS = 4
_MAX_RECORDS = 100_000
_MAX_PREVIEW = 100
_FORMATS = {"jsonl": "records.jsonl", "csv": "records.csv"}
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,120}\Z")
_SHA = re.compile(r"[a-f0-9]{64}\Z")


@dataclass(frozen=True, slots=True)
class VerifiedDeliveryPreview:
    run_id: str
    format: str
    placement: str
    files_verified: int
    records_total: int
    records: tuple[dict[str, Any], ...]


class VerifiedDeliveryUnavailableError(ValueError):
    """No complete set of committed products was verified."""


def _unavailable(reason: str) -> VerifiedDeliveryUnavailableError:
    return VerifiedDeliveryUnavailableError("无法核验指定运行的本机交付：" + reason)


def _clean_path(path: Path, *, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    match = stat.S_ISDIR if directory else stat.S_ISREG
    if (not match(info.st_mode) or path.resolve() != path
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise _unavailable("交付文件或目录的位置不可核验")
    return info


@dataclass(frozen=True, slots=True)
class _Receipt:
    size: int
    digest: str


@dataclass(frozen=True, slots=True)
class _Delivery:
    receipt: dict[str, _Receipt]
    records: int
    fmt: str


def _load_delivery(workspace: Path, output: Path, run_id: str, fmt: str | None) -> _Delivery:
    path = workspace / "state.sqlite3"
    _clean_path(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as conn:
        conn.execute("PRAGMA query_only=ON")
        # One SELECT has one SQLite read snapshot. No opening StateStore,
        # migration, queue reconciliation, file output or change to run state.
        data = conn.execute("""
            SELECT CASE WHEN length(r.summary_json) <= ? THEN r.summary_json END,
                   CASE WHEN length(e.result_json) <= ? THEN e.result_json END,
                   CASE WHEN length(c.payload_json) <= ? THEN c.payload_json END
              FROM runs AS r
              JOIN export_commits AS e ON e.run_id = r.run_id
              JOIN stage_checkpoints AS c ON c.run_id = r.run_id AND c.idempotency_key = e.idempotency_key
             WHERE r.run_id = ? AND r.status = 'succeeded' AND r.finished_at IS NOT NULL AND r.finished_at != ''
               AND e.idempotency_key = ? AND e.status = 'succeeded' AND e.exporter = 'default'
               AND c.stage = 'export_input' AND c.status = 'succeeded'
        """, (_MAX_METADATA, _MAX_METADATA, _MAX_METADATA, run_id, run_id + ":export:default")).fetchone()
    if data is None or any(not isinstance(item, str) for item in data):
        raise _unavailable("没有已结束的成功默认导出与文件回执")
    history, commit, proof = (json.loads(item) for item in data)
    if not all(isinstance(item, dict) for item in (history, commit, proof)):
        raise _unavailable("回执结构无效")
    exported = history.get("export")
    if (history.get("run_id") != run_id or history.get("status") != "succeeded"
            or not isinstance(exported, dict) or exported.get("delivery_outcome") is not None
            or exported.get("plugin_exporters", {}) != {} or commit.get("run_id") != run_id):
        raise _unavailable("不是单一内置默认交付")
    terminal_export = {key: value for key, value in exported.items() if key != "plugin_exporters"}
    fingerprint = proof.get("fingerprint")
    if terminal_export != commit or not isinstance(fingerprint, str) or not _SHA.fullmatch(fingerprint):
        raise _unavailable("本次终态与默认导出的提交不是同一份")
    files, receipts = commit.get("files"), proof.get("output_receipts")
    if (not isinstance(files, dict) or exported.get("files") != files or not isinstance(receipts, dict)
            or not 1 <= len(files) == len(receipts) <= _MAX_PRODUCTS):
        raise _unavailable("运行与默认导出回执不一致")
    expected: dict[str, _Receipt] = {}
    for name, value in receipts.items():
        if not isinstance(name, str) or name in {".", ".."} or not _NAME.fullmatch(name):
            raise _unavailable("交付含不受支持的路径")
        if not isinstance(value, dict):
            raise _unavailable("产物摘要结构无效")
        size, digest = value.get("size"), value.get("sha256")
        if type(size) is not int or size < 0 or not isinstance(digest, str) or not _SHA.fullmatch(digest):
            raise _unavailable("产物摘要结构无效")
        expected[name] = _Receipt(size, digest)
    if not all(isinstance(value, str) for value in files.values()):
        raise _unavailable("交付文件映射无效")
    if set(files.values()) != {str(output / name) for name in expected} or files.get("summary") != str(output / "summary.json"):
        raise _unavailable("仅支持原工作区默认交付")
    if sum(entry.size for entry in expected.values()) > _MAX_TOTAL:
        raise _unavailable("超出本地读回大小范围")
    fmt = fmt or ("jsonl" if "jsonl" in files else "csv")
    leaf = _FORMATS.get(fmt)
    count = commit.get("records")
    if (leaf is None or files.get(fmt) != str(output / leaf) or leaf not in expected
            or type(count) is not int or not 0 <= count <= _MAX_RECORDS):
        raise _unavailable("没有声明该格式或记录数不可核验")
    if expected[leaf].size > _MAX_RECORD_FILE:
        raise _unavailable("超出本地记录预览大小范围")
    return _Delivery(expected, count, fmt)


def _read_matching(path: Path, receipt: _Receipt, *, capture: bool = False) -> bytes | None:
    """Check exact bytes from one file handle; never parse a second open."""
    try:
        observed = _clean_path(path)
        if observed.st_size != receipt.size:
            return None
        digest = hashlib.sha256()
        remaining = receipt.size
        result: list[bytes] = []
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(observed, opened):
                return None
            while remaining:
                block = stream.read(min(remaining, 1024 * 1024))
                if not block:
                    return None
                remaining -= len(block)
                digest.update(block)
                if capture:
                    result.append(block)
            if stream.read(1):
                return None
            after = os.fstat(stream.fileno())
            if (after.st_size, after.st_mtime_ns) != (observed.st_size, observed.st_mtime_ns):
                return None
        if digest.hexdigest() != receipt.digest:
            return None
        return b"".join(result)
    except (OSError, VerifiedDeliveryUnavailableError):
        return None


def _backups(output: Path) -> list[Path]:
    # A known rollback directory is only a location to seek matching bytes,
    # never an independent owner or a source of newer data.
    with os.scandir(output) as entries:
        names = [item.name for item in islice(entries, _MAX_OUTPUT_ENTRIES + 1)]
    if len(names) > _MAX_OUTPUT_ENTRIES:
        return []
    result = []
    for name in names:
        if not name.startswith(".delivery-"):
            continue
        stage = output / name
        directory = stage / ".rollback"
        try:
            _clean_path(stage, directory=True)
            _clean_path(directory, directory=True)
        except (OSError, VerifiedDeliveryUnavailableError):
            continue
        result.append(directory)
    return result if len(result) <= _MAX_ACTIVE_BACKUPS else []


def _checked_bytes(delivery: _Delivery, output: Path) -> tuple[bytes, str]:
    selected = _FORMATS[delivery.fmt]
    record: bytes | None = None
    missing: dict[str, _Receipt] = {}
    for name, receipt in delivery.receipt.items():
        data = _read_matching(output / name, receipt, capture=name == selected)
        if data is None:
            missing[name] = receipt
        elif name == selected:
            record = data
    if not missing and record is not None:
        return record, "published"
    for rollback in _backups(output):
        candidate = record
        for name, receipt in missing.items():
            data = _read_matching(rollback / name, receipt, capture=name == selected)
            if data is None:
                break
            if name == selected:
                candidate = data
        else:
            if candidate is not None:
                return candidate, "prior_receipt_in_rollback"
    raise _unavailable("文件与已确认回执不一致，未读入本次工作文件")


def _preview(data: bytes, fmt: str, run_id: str, count: int, limit: int) -> tuple[dict[str, Any], ...]:
    text = data.decode("utf-8-sig" if fmt == "csv" else "utf-8")
    rows: Iterator[Any]
    if fmt == "jsonl":
        rows = (json.loads(line) for line in io.StringIO(text) if line.strip())
    else:
        csv_rows = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        fields = csv_rows.fieldnames
        if not fields or len(fields) != len(set(fields)):
            raise _unavailable("CSV 列名不可核验")
        rows = csv_rows
    result: list[dict[str, Any]] = []
    position = 0
    for row in rows:
        position += 1
        if (position > count or not isinstance(row, dict)
                or (fmt == "jsonl" and row.get("run_id") != run_id)
                or (fmt == "csv" and (None in row or any(v is None for v in row.values())))):
            raise _unavailable("记录与已核验运行不一致")
        if position <= limit:
            result.append(row)
    if position != count:
        raise _unavailable("记录数与已确认回执不一致")
    return tuple(result)


def verified_rolling_delivery(workspace: Path, run_id: str) -> bool:
    """Match the same strict terminal receipt, only against rolling files.

    Writers may use this under their existing lease as a conservative
    cleanup condition. A rollback candidate never counts as a released new
    generation, and a missing or unreadable receipt is not positive proof.
    """
    directory = workspace.resolve()
    output = directory / "output"
    try:
        _clean_path(output, directory=True)
        delivery = _load_delivery(directory, output, run_id, None)
        selected = _FORMATS[delivery.fmt]
        data = b""
        for name, receipt in delivery.receipt.items():
            matched = _read_matching(output / name, receipt, capture=name == selected)
            if matched is None:
                return False
            if name == selected:
                data = matched
        _preview(data, delivery.fmt, run_id, delivery.records, 1)
        return True
    except (OSError, ValueError, sqlite3.Error, csv.Error, RecursionError):
        return False


def read_verified_delivery(
    workspace: str | Path, run_id: str, *, fmt: str | None = None, limit: int = 20,
) -> VerifiedDeliveryPreview:
    """Preview one complete receipt-matched local snapshot; fail closed otherwise.

    Does not authenticate a publisher or re-check source facts. Only sole,
    successful built-in default exports at the original paths are supported.
    """
    if not isinstance(run_id, str) or not 1 <= len(run_id) <= 128:
        raise _unavailable("需要明确的运行 ID")
    if ((fmt is not None and (not isinstance(fmt, str) or fmt not in _FORMATS))
            or type(limit) is not int or not 1 <= limit <= _MAX_PREVIEW):
        raise _unavailable("仅支持 CSV/JSONL，预览条数为 1–100")
    directory = Path(workspace).expanduser().resolve()
    output = directory / "output"
    try:
        _clean_path(output, directory=True)
        delivery = _load_delivery(directory, output, run_id, fmt)
        data, placement = _checked_bytes(delivery, output)
        records = _preview(data, delivery.fmt, run_id, delivery.records, limit)
    except (OSError, sqlite3.Error, UnicodeError, json.JSONDecodeError, csv.Error, RecursionError):
        raise _unavailable("本地状态库或文件不可用，未显示其他代次") from None
    return VerifiedDeliveryPreview(run_id, delivery.fmt, placement, len(delivery.receipt), delivery.records, records)
