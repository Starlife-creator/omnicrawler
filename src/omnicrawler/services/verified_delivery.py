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
from contextlib import closing, contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.errors import OmniCrawlError

if TYPE_CHECKING:
    from ..core.config import AppConfig
    from ..pipeline.delivery_cutoff import DeliveryCutoff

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
_RUN_ID = re.compile(r"[a-f0-9]{32}\Z")
_TERMINAL_STAGE = "export_terminal_ready"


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


@contextmanager
def _delivery_reader(path: Path, snapshot: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
    if snapshot is not None:
        yield snapshot
        return
    _clean_path(path)
    from .workspace_databases import sqlite_payload_stamp

    # A plain mode=ro connection creates -wal/-shm sidecars on a closed WAL
    # database. When there is no non-empty journal, an immutable read is the
    # same committed snapshot without writing next to the old evidence.
    try:
        sqlite_payload_stamp(path)
        uri = path.as_uri() + "?mode=ro&immutable=1"
    except ValueError:
        uri = path.as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
        conn.execute("PRAGMA query_only=ON")
        yield conn


def _load_delivery(
    workspace: Path, output: Path, run_id: str, fmt: str | None, snapshot: sqlite3.Connection | None = None,
) -> _Delivery:
    with _delivery_reader(workspace / "state.sqlite3", snapshot) as conn:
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
    from ..core.utils import json_text

    try:
        same_export = json_text(terminal_export) == json_text(commit)
    except (TypeError, ValueError, RecursionError):
        same_export = False
    if not same_export or not isinstance(fingerprint, str) or not _SHA.fullmatch(fingerprint):
        raise _unavailable("本次终态与默认导出的提交不是同一份")
    return _parse_receipt_products(output, commit, proof, fmt)


def _parse_receipt_products(output: Path, commit: dict[str, Any], proof: dict[str, Any], fmt: str | None) -> _Delivery:
    """Validate file contracts; the caller decides whether this is terminal authority."""
    files, receipts = commit.get("files"), proof.get("output_receipts")
    if (not isinstance(files, dict) or not isinstance(receipts, dict)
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


def verified_rolling_delivery(workspace: Path, run_id: str, *, _snapshot: sqlite3.Connection | None = None) -> bool:
    """Match the same strict terminal receipt, only against rolling files.

    Writers may use this under their existing lease as a conservative
    cleanup condition. A rollback candidate never counts as a released new
    generation, and a missing or unreadable receipt is not positive proof.
    """
    directory = workspace.resolve()
    output = directory / "output"
    try:
        _clean_path(output, directory=True)
        delivery = _load_delivery(directory, output, run_id, None, _snapshot)
        return _rolling_matches(output, delivery, run_id)
    except (OSError, ValueError, sqlite3.Error, csv.Error, RecursionError):
        return False


def _rolling_matches(output: Path, delivery: _Delivery, run_id: str) -> bool:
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


@dataclass(frozen=True, slots=True)
class PendingDeliveryCustody:
    """A reason to preserve an interrupted event, never proof of a terminal."""

    run_id: str
    previous_run_id: str

    def guidance(self) -> str:
        return (
            f"运行 {self.run_id} 的交付回执和原文件仍在，但运行没有确认终态。"
            "为避免覆盖原事件，未继续或重导。请先保留并归档整个原工作区和回滚材料；"
            f"在原工作区按运行 ID {self.previous_run_id} 核验上一份交付。"
            "如需另跑，请使用新工作区，不要覆盖这个工作区。"
        )


def pending_delivery_custody(
    config: AppConfig, *, _snapshot: sqlite3.Connection | None = None,
) -> PendingDeliveryCustody | None:
    """Recognize only the original, opt-in, ordinary file task with both generations intact.

    This diagnostic never finalizes the pending run. Writers must call it again
    under the existing workspace lease before trying to continue or overwrite.
    """
    from ..templates.capture import config_digest

    task_id = config.section("project").get("task_id")
    outputs = config.section("outputs")
    if (config.trial or config.source_kind != "file" or not config.section("source").get("local_files")
            or not isinstance(task_id, str) or not task_id or outputs.get("retain_verified_previous") is not True
            or outputs.get("exporter", "default") != "default" or outputs.get("plugin_exporters")):
        return None
    workspace = config.workspace.resolve()
    output, database = workspace / "output", workspace / "state.sqlite3"
    try:
        _clean_path(output, directory=True)
        _clean_path(database)
        with _delivery_reader(database, _snapshot) as conn:
            row = conn.execute("""
                SELECT r.run_id,
                       CASE WHEN length(s.payload_json) <= ? THEN s.payload_json END,
                       CASE WHEN length(e.result_json) <= ? THEN e.result_json END,
                       CASE WHEN length(c.payload_json) <= ? THEN c.payload_json END,
                       (SELECT p.run_id FROM runs AS p
                         JOIN run_identities AS pi ON pi.run_id=p.run_id
                        WHERE p.rowid < r.rowid AND pi.task_key = i.task_key
                          AND p.config_path = r.config_path AND p.status = 'succeeded'
                        ORDER BY p.rowid DESC LIMIT 1)
                  FROM runs AS r
                  JOIN run_identities AS i ON i.run_id = r.run_id
                  JOIN stage_checkpoints AS s ON s.run_id = r.run_id
                  JOIN export_commits AS e ON e.run_id = r.run_id
                  JOIN stage_checkpoints AS c ON c.run_id = r.run_id AND c.idempotency_key = e.idempotency_key
                 WHERE r.rowid = (SELECT MAX(rowid) FROM runs)
                   AND i.task_key = ?
                   AND r.status IN ('running','retrying') AND r.finished_at IS NULL
                   AND s.stage = 'setup' AND s.idempotency_key = 'setup' AND s.status = 'succeeded'
                   AND e.idempotency_key = r.run_id || ':export:default' AND e.exporter = 'default'
                   AND e.status = 'succeeded' AND c.stage = 'export_input' AND c.status = 'succeeded'
            """, (_MAX_METADATA, _MAX_METADATA, _MAX_METADATA, "id:" + task_id)).fetchone()
        if row is None or any(not isinstance(value, str) for value in row):
            return _pending_uncommitted_rollback(config, workspace, output, database, task_id, _snapshot)
        run_id, setup_raw, commit_raw, proof_raw, previous_run = row
        setup, commit, proof = (json.loads(value) for value in (setup_raw, commit_raw, proof_raw))
        if (not all(isinstance(value, dict) for value in (setup, commit, proof))
                or setup.get("config_sha256") != config_digest(config)
                or commit.get("run_id") != run_id or not isinstance(proof.get("fingerprint"), str)
                or not _SHA.fullmatch(proof["fingerprint"])):
            return None
        delivery = _parse_receipt_products(output, commit, proof, None)
        if not _rolling_matches(output, delivery, run_id):
            return None
        previous_run = _previous_rollback_delivery(
            database, workspace, run_id, "id:" + task_id, setup.get("config_sha256"), _snapshot,
        )
        if previous_run is None:
            return None
        return PendingDeliveryCustody(run_id, previous_run)
    except (OSError, ValueError, sqlite3.Error, csv.Error, RecursionError):
        return None


def _previous_rollback_delivery(
    database: Path, workspace: Path, run_id: str, task_key: str, expected_digest: object,
    snapshot: sqlite3.Connection | None,
) -> str | None:
    """Find the newest earlier succeeded predecessor with a verified rollback delivery.

    A no-op succeeded run has no export receipt and cannot be read back; it must not
    mask an older published generation kept in rollback custody.
    """
    try:
        with _delivery_reader(database, snapshot) as conn:
            rows = conn.execute("""
                SELECT p.run_id, s.payload_json FROM runs AS p
                  JOIN run_identities AS pi ON pi.run_id = p.run_id
                  LEFT JOIN stage_checkpoints AS s ON s.run_id = p.run_id
                    AND s.stage = 'setup' AND s.idempotency_key = 'setup' AND s.status = 'succeeded'
                 WHERE p.rowid < (SELECT rowid FROM runs WHERE run_id=?)
                   AND pi.task_key = ? AND p.status = 'succeeded'
                 ORDER BY p.rowid DESC
            """, (run_id, task_key)).fetchall()
        for row in rows:
            previous = str(row[0])
            raw_setup = row[1]
            try:
                if not isinstance(raw_setup, str):
                    continue
                setup = json.loads(raw_setup)
                if not isinstance(setup, dict) or setup.get("config_sha256") != expected_digest:
                    continue
                if read_verified_delivery(workspace, previous, limit=1, _snapshot=snapshot).placement == "prior_receipt_in_rollback":
                    return previous
            except (OSError, ValueError, sqlite3.Error, csv.Error, RecursionError):
                continue
    except (OSError, ValueError, sqlite3.Error, csv.Error, RecursionError):
        return None
    return None


def _pending_uncommitted_rollback(
    config: AppConfig, workspace: Path, output: Path, database: Path, task_id: str,
    snapshot: sqlite3.Connection | None,
) -> PendingDeliveryCustody | None:
    """Recognize a crash between switching public files and the export commit.

    The ordinary path swaps staged files into place before confirming the receipt. A
    hard exit in that window leaves the new public files, the old receipt in
    ``.rollback`` and a running export commit. The succeeded-commit query above cannot
    see it; without this fallback a new writer would not be warned to preserve custody.
    """
    from ..templates.capture import config_digest

    try:
        with _delivery_reader(database, snapshot) as conn:
            row = conn.execute("""
                SELECT r.run_id, s.payload_json
                  FROM runs AS r
                  JOIN run_identities AS i ON i.run_id = r.run_id
                  JOIN stage_checkpoints AS s ON s.run_id = r.run_id
                 WHERE r.rowid = (SELECT MAX(rowid) FROM runs)
                   AND i.task_key = ?
                   AND r.status IN ('running','retrying') AND r.finished_at IS NULL
                   AND s.stage = 'setup' AND s.idempotency_key = 'setup' AND s.status = 'succeeded'
            """, ("id:" + task_id,)).fetchone()
        if row is None or not isinstance(row[0], str) or not isinstance(row[1], str):
            return None
        run_id = str(row[0])
        setup_raw = row[1]
        setup = json.loads(setup_raw)
        if not isinstance(setup, dict) or setup.get("config_sha256") != config_digest(config):
            return None
        if not _backups(output):
            return None
        previous_run = _previous_rollback_delivery(
            database, workspace, run_id, "id:" + task_id, setup.get("config_sha256"), snapshot,
        )
        if previous_run is None:
            return None
        return PendingDeliveryCustody(run_id, previous_run)
    except (OSError, ValueError, sqlite3.Error, csv.Error, RecursionError):
        return None


class PendingDeliveryCustodyError(OmniCrawlError):
    """The interrupted event needs preservation, not another try in this workspace."""

    code = "pending_delivery_custody"
    suggestion = "请先归档整个原工作区和回滚材料；如需另跑，请使用新工作区。"


def require_no_pending_delivery_custody(config: AppConfig) -> None:
    pending = pending_delivery_custody(config)
    if pending is not None:
        raise PendingDeliveryCustodyError(pending.guidance())


def _terminal_scope(config: AppConfig) -> bool:
    outputs = config.section("outputs")
    task_id = config.section("project").get("task_id")
    notices = config.section("updates").get("notifications", {})
    return (
        not config.trial and config.source_kind == "file"
        and bool(config.section("source").get("local_files"))
        and isinstance(task_id, str) and bool(task_id)
        and outputs.get("retain_verified_previous") is True
        and outputs.get("exporter", "default") == "default" and not outputs.get("plugin_exporters")
        and outputs.get("page_markdown") is not True
        and notices.get("enabled") is not True and notices.get("include_removed") is not True
        and not config.section("download").get("verified_pdf_manifest")
        and "plugin_batch" not in config.section("extract")
    )


def _terminal_digest(value: object) -> str:
    from ..core.utils import json_text

    return hashlib.sha256(json_text(value).encode("utf-8")).hexdigest()


def _summary_bytes(summary: dict[str, Any]) -> bytes:
    # Same bytes as the existing compatibility writer, not a second summary.
    return json.dumps(summary, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def record_terminal_readiness(config: AppConfig, cutoff: DeliveryCutoff, summary: dict[str, Any]) -> None:
    """Called only after required local effects, including the original summary, returned."""
    from ..templates.capture import config_digest

    received, exported = cutoff.confirmed, summary.get("export")
    if (not cutoff.preserving_previous or received is None or not _terminal_scope(config)
            or summary.get("run_id") != cutoff.run_id or summary.get("status") != "succeeded"
            or not isinstance(exported, dict) or exported.get("plugin_exporters", {}) != {}
            or {key: val for key, val in exported.items() if key != "plugin_exporters"} != received.result
            or received.result.get("delivery_outcome") is not None):
        return
    data = _summary_bytes(summary)
    if len(data) > _MAX_METADATA:
        return  # The cold reader deliberately will not load an unbounded summary.
    cutoff.state.save_checkpoint(cutoff.run_id, _TERMINAL_STAGE, f"{cutoff.run_id}:export:default", {
        "format": 1, "generation": cutoff.generation, "config_sha256": config_digest(config),
        "input_digest": received.digest, "fingerprint": received.fingerprint,
        "receipts_sha256": _terminal_digest(received.receipts),
        "summary_sha256": hashlib.sha256(data).hexdigest(), "summary_size": len(data),
    })


@dataclass(frozen=True, slots=True)
class _TerminalRecord:
    status: str
    seal: dict[str, Any]
    setup: dict[str, Any]
    result: dict[str, Any]
    proof: dict[str, Any]


def _terminal_record(db: sqlite3.Connection, identity: tuple[str, str, str]) -> _TerminalRecord | None:
    data = db.execute("""
        SELECT r.status,
               CASE WHEN length(t.payload_json)<=4096 THEN t.payload_json END,
               CASE WHEN length(s.payload_json)<=? THEN s.payload_json END,
               CASE WHEN length(e.result_json)<=? THEN e.result_json END,
               CASE WHEN length(p.payload_json)<=? THEN p.payload_json END
          FROM runs r JOIN run_identities i USING(run_id)
          JOIN export_commits e ON e.run_id=r.run_id AND e.idempotency_key=r.run_id||':export:default'
          JOIN stage_checkpoints t ON t.run_id=r.run_id AND t.stage=? AND t.idempotency_key=e.idempotency_key
          JOIN stage_checkpoints p ON p.run_id=r.run_id AND p.stage='export_input' AND p.idempotency_key=e.idempotency_key
          JOIN stage_checkpoints s ON s.run_id=r.run_id AND s.stage='setup' AND s.idempotency_key='setup'
         WHERE r.rowid=(SELECT MAX(rowid) FROM runs) AND r.run_id=? AND r.config_path=? AND i.task_key=?
           AND ((r.status='running' AND r.finished_at IS NULL)
                OR (r.status='succeeded' AND r.finished_at IS NOT NULL AND r.finished_at!=''))
           AND e.exporter='default' AND e.status='succeeded'
           AND t.status='succeeded' AND s.status='succeeded' AND p.status='succeeded'
    """, (_MAX_METADATA, _MAX_METADATA, _MAX_METADATA, _TERMINAL_STAGE, *identity)).fetchone()
    if data is None or any(not isinstance(value, str) for value in data):
        return None
    record = [json.loads(value) for value in data[1:]]
    if not all(isinstance(value, dict) for value in record):
        return None
    seal, setup, result, proof = record
    return _TerminalRecord(data[0], seal, setup, result, proof)


def _db_stamp(database: Path) -> tuple[os.stat_result, tuple[int, int, int, int]]:
    from ..core.database_lease import pending_restore_path
    from .workspace_databases import sqlite_payload_stamp

    info = _clean_path(database)
    if not info.st_ino:
        raise _unavailable("原状态库的文件身份不可核验")
    for suffix in ("-wal", "-journal", "-shm"):
        sidecar = database.with_name(database.name + suffix)
        try:
            sidecar.lstat()
        except FileNotFoundError:
            continue
        _clean_path(sidecar)
    if pending_restore_path(database).exists():
        raise _unavailable("原状态库还有未完成的回滚操作")
    stamp = sqlite_payload_stamp(database)
    if stamp != (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
        raise _unavailable("原状态库已变化")
    return info, stamp


def recover_local_terminal(config: AppConfig, run_id: str) -> str:
    """Confirm only the explicitly selected original run under the caller's session lease."""
    from ..core.file_lock import file_lock
    from ..runtime.run_control import DeliveryClaim, RunControl, generation_stopped
    from ..security.paths import require_workspace_path
    from ..state import StateStore
    from ..state.migrations import SCHEMA_VERSION
    from ..state.state_store_runs import export_input_snapshot_digest
    from ..templates.capture import config_digest

    denied = PendingDeliveryCustodyError("未能按原运行确认终态；没有继续采集、重导或覆盖上一份交付。")
    if not _RUN_ID.fullmatch(run_id) or not _terminal_scope(config):
        raise denied
    root = config.workspace.resolve()
    config_sha = config_digest(config)
    lock = root / ".export-delivery.lock"
    database = root / "state.sqlite3"
    identity = (run_id, str(config.path), "id:" + config.section("project")["task_id"])
    try:
        if require_workspace_path(lock, root=root, what="delivery lock") != lock:
            raise denied
        with file_lock(lock, timeout=0):
            info, stamp = _db_stamp(database)
            # Plain mode=ro may create WAL/SHM files. An immutable snapshot is
            # safe only when there is no unmerged journal and the stamp stays stable.
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1.0)) as view:
                view.row_factory = sqlite3.Row
                view.execute("BEGIN")
                if view.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                    raise denied
                observed = _terminal_record(view, identity)
                if observed is None or type(observed.seal.get("format")) is not int or observed.seal["format"] != 1:
                    raise denied
                val = observed.seal
                generation = val.get("generation")
                digest, size = val.get("summary_sha256"), val.get("summary_size")
                if (val.get("config_sha256") != config_sha or not isinstance(generation, str)
                        or not _RUN_ID.fullmatch(generation) or not isinstance(digest, str) or not _SHA.fullmatch(digest)
                        or type(size) is not int or not 1 <= size <= _MAX_METADATA
                        or observed.setup.get("control_generation") != generation
                        or observed.setup.get("config_sha256") != config_sha or observed.result.get("run_id") != run_id
                        or observed.proof.get("fingerprint") != val.get("fingerprint")
                        or _terminal_digest(observed.proof.get("output_receipts")) != val.get("receipts_sha256")):
                    raise denied
                if observed.status == "succeeded":
                    if verified_rolling_delivery(root, run_id, _snapshot=view) and _db_stamp(database)[1] == stamp:
                        return "already_confirmed"  # No writer, audit record, or second terminal transition.
                    raise denied
                pending = pending_delivery_custody(config, _snapshot=view)
                if pending is None or pending.run_id != run_id:
                    raise denied  # B and A are checked independently from this same SQLite view.
                summary_path = root / "output" / "pipeline_summary.json"
                data = _read_matching(summary_path, _Receipt(size, digest), capture=True)
                summary = json.loads(data) if data else None
                if (not isinstance(summary, dict) or summary.get("run_id") != run_id
                        or summary.get("status") != "succeeded" or summary.get("pdf_delivery") is not None
                        or summary.get("pipeline_summary") != str(summary_path)):
                    raise denied
                exported = summary.get("export")
                if (not isinstance(exported, dict) or exported.get("plugin_exporters", {}) != {}
                        or {name: value for name, value in exported.items() if name != "plugin_exporters"} != observed.result
                        or export_input_snapshot_digest(view, run_id) != val.get("input_digest")):
                    raise denied
                # A newer layout or a broken/partial schema is not repaired here.
                view.execute("SELECT from_state,to_state,reason,details_json,created_at,run_id FROM run_state_events LIMIT 0")
            control = RunControl(root)
            control_lock = control.path.with_suffix(".lock")
            if _db_stamp(database)[1] != stamp or require_workspace_path(control_lock, root=root) != control_lock:
                raise denied
            _clean_path(control.path)
            if generation_stopped(control.read(), generation):
                raise denied
            with StateStore.open_existing_for_claim(database, info) as state:
                state.finish_run(
                    run_id, "succeeded", summary, delivery_claim=DeliveryClaim(control.path, generation),
                    verify_delivery_state=lambda: (
                        _terminal_record(state.conn, identity) == observed
                        and state.export_input_digest(run_id) == val["input_digest"]
                    ),
                )
            # No reliable ownership of the prior process' rollback directory. Leave it intact.
            return "confirmed"
    except (OSError, ValueError, TypeError, sqlite3.Error, RuntimeError):
        raise denied from None


def read_verified_delivery(
    workspace: str | Path, run_id: str, *, fmt: str | None = None, limit: int = 20,
    _snapshot: sqlite3.Connection | None = None,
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
        delivery = _load_delivery(directory, output, run_id, fmt, _snapshot)
        data, placement = _checked_bytes(delivery, output)
        records = _preview(data, delivery.fmt, run_id, delivery.records, limit)
    except (OSError, sqlite3.Error, UnicodeError, json.JSONDecodeError, csv.Error, RecursionError):
        raise _unavailable("本地状态库或文件不可用，未显示其他代次") from None
    return VerifiedDeliveryPreview(run_id, delivery.fmt, placement, len(delivery.receipt), delivery.records, records)
