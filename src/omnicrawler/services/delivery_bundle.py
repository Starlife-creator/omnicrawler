"""Small, offline data handoff: an explicit run, explicit fields and a checked JSONL."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import struct
from collections import Counter
from collections.abc import Generator, Iterable, Iterator
from contextlib import closing, contextmanager
from itertools import islice
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import IO, Any
from zipfile import ZIP_STORED, ZipFile

from ..core.run_state import TERMINAL_RUN_STATES
from ..core.utils import json_text
from ..quality.delivery_privacy import DeliveryPrivacy
from ..state.record_alias_evidence import ALIAS_EVIDENCE_SQL
from ..state.state_store_discovery import run_end_coverage
from .delivery_views import (
    _MISSING,
    DeliveryView,
    field_names,
    field_value,
    load_unique_json,
    project_fields,
    validate_field_paths,
)
from .result_facets import classify_record_quality

_MANIFEST = "datapackage.json"
# Our two-member format never uses ZIP64, split archives or archive comments.
_ZIP_FOOTER = struct.Struct("<4s4H2IH")
_MAX_DIRECTORY = 16 * 1024
_RECORDS = "records.jsonl"
_MAX_BYTES = 256 * 1024 * 1024
_MAX_ROW = 4 * 1024 * 1024
_MAX_MANIFEST = 512 * 1024
_MAX_SOURCE_ROW_BYTES = 16 * 1024 * 1024
_MAX_PREVIEW_LIMIT = 100
_MAX_PREVIEW_SCAN_ROWS = 10_000
_MAX_PREVIEW_SCAN_BYTES = 16 * 1024 * 1024
_TYPES = {type(None): "null", bool: "boolean", int: "integer", float: "number", str: "string",
          dict: "object", list: "array"}
_RUN_ID = re.compile(r"[a-zA-Z0-9_-]{1,80}")


def _row(raw: str | bytes) -> dict[str, Any]:
    value = load_unique_json(raw)
    if not isinstance(value, dict):
        raise ValueError("交付记录必须是 JSON 对象")
    # Reject infinity/NaN even when it occurs inside a selected object or array.
    json_text(value)
    return value


def _profile(rows: Iterable[bytes], fields: tuple[tuple[str, ...], ...]) -> dict[str, Any]:
    # An archive on disk is never trusted as already parsed.
    return _profile_entries(((None, line) for line in rows), fields)


def _profile_entries(rows: Iterable[tuple[dict[str, Any] | None, bytes]],
                     fields: tuple[tuple[str, ...], ...]) -> dict[str, Any]:
    types: dict[tuple[str, ...], set[str]] = {field: set() for field in fields}
    present = dict.fromkeys(fields, 0)
    digest = hashlib.sha256()
    count = size = 0
    for projected, line in rows:
        size += len(line)
        if len(line) > _MAX_ROW or size > _MAX_BYTES or not line.endswith(b"\n"):
            raise ValueError("交付内容超过限额或不是逐行 JSON")
        row = _row(line) if projected is None else projected
        if row != project_fields(row, fields):
            raise ValueError("结果存在未声明字段")
        for path in fields:
            value = field_value(row, path)
            if value is not _MISSING:
                types[path].add(_TYPES[type(value)])
                present[path] += 1
        digest.update(line)
        count += 1
    return {"path": _RECORDS, "format": "jsonl", "bytes": size, "sha256": digest.hexdigest(), "rows": count,
            "schema": {"fields": [
                {**({"name": path[0]} if len(path) == 1 else {"path": list(path)}),
                 "observed_types": sorted(types[path]), "missing": count - present[path]}
                for path in fields
            ]}}


def _run_receipt(status: str, run_id: str, summary_json: str | None) -> dict[str, str]:
    if not _RUN_ID.fullmatch(run_id) or (status not in TERMINAL_RUN_STATES and status != "partial"):
        raise ValueError("请指定已结束的运行")
    summary = load_unique_json(summary_json or "{}")
    if not isinstance(summary, dict):
        raise ValueError("运行回执无效")
    export = summary.get("export") or {}
    delivery = (export.get("delivery") or {}) if isinstance(export, dict) else {}
    frontier = summary.get("frontier") or {}
    incomplete = (
        status != "succeeded"
        or bool(summary.get("errors"))
        or run_end_coverage(summary, run_id)["observed_traversal"] == "partial"
        or isinstance(frontier, dict) and any(frontier.get(key) for key in ("pending", "in_progress", "failed", "blocked"))
        or isinstance(delivery, dict) and bool(delivery.get("frontier_pending") or delivery.get("budget_exhausted"))
    )
    return {"id": run_id, "status": status, "coverage": "partial" if incomplete else "not_asserted"}


@contextmanager
def _delivery_run(database: Path, run_id: str) -> Iterator[tuple[sqlite3.Connection, dict[str, str]]]:
    uri = database.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("BEGIN")
        stored = conn.execute("SELECT status, summary_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if stored is None:
            raise ValueError("找不到所选运行")
        from ..pipeline.ordered_sse import require_nonordered_row_delivery

        require_nonordered_row_delivery(conn, run_id)
        yield conn, _run_receipt(stored[0], run_id, stored[1])


class _PreviewScanLimitError(Exception):
    """The next preview source record exceeds the scan budget."""


def _projected_row(
    data: dict[str, Any], evidence: dict[str, Any] | None, selection: tuple[tuple[str, ...], ...],
    privacy: DeliveryPrivacy, redactions: Counter[str] | None, *, preview: bool = False,
    comparable: set[tuple[str, ...]] | None = None,
) -> tuple[dict[str, Any], bytes]:
    if comparable is not None:
        # Current row only. Discard transformed paths during the real projection;
        # do not keep any source values or infer masking from output characters.
        comparable.clear()
        comparable.update(selection)
    source = privacy.prepare_aliases_for_projection(data, evidence, comparable=comparable)
    selected = privacy.sanitize(project_fields(source, selection), counts=redactions, comparable=comparable)
    line = (json.dumps(selected, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    if len(line) > _MAX_ROW:
        if preview:
            raise _PreviewScanLimitError
        raise ValueError("交付记录超过单行限额")
    return selected, line


def _projected_rows(
    conn: sqlite3.Connection, run_id: str, selection: tuple[tuple[str, ...], ...], quality: tuple[str, ...], *,
    privacy: DeliveryPrivacy, preview: bool = False, redactions: Counter[str] | None = None,
    comparable: set[tuple[str, ...]] | None = None,
) -> Generator[tuple[dict[str, Any], bytes], None, None]:
    if any(privacy.sensitive_key(part) for path in selection for part in path):
        raise ValueError("交付字段名称包含敏感信息")
    row_budget = min(_MAX_SOURCE_ROW_BYTES, _MAX_PREVIEW_SCAN_BYTES) if preview else _MAX_SOURCE_ROW_BYTES
    cursor = conn.execute(
        f"""
        WITH source AS (
            SELECT data_json, CASE WHEN ? THEN evidence_json WHEN ? THEN {ALIAS_EVIDENCE_SQL} END AS evidence,
                   created_at, record_id
            FROM records WHERE run_id=?
        ), sized AS (
            SELECT *, length(CAST(data_json AS BLOB)) + coalesce(length(CAST(evidence AS BLOB)), 0) AS bytes
            FROM source
        )
        -- A single outer ORDER BY/LIMIT lets older SQLite stream the index without a second sort.
        SELECT CASE WHEN bytes <= ? THEN data_json END, CASE WHEN bytes <= ? THEN evidence END, bytes
        FROM sized ORDER BY created_at, record_id LIMIT ?
        """,
        (bool(quality), privacy.enabled, run_id, row_budget, row_budget, _MAX_PREVIEW_SCAN_ROWS + 1 if preview else -1),
    )
    statuses = set(quality)
    used = 0
    with closing(cursor):
        for index, (data, evidence, size) in enumerate(cursor, 1):
            used += size
            if preview and (index > _MAX_PREVIEW_SCAN_ROWS or used > _MAX_PREVIEW_SCAN_BYTES):
                raise _PreviewScanLimitError
            if size > _MAX_SOURCE_ROW_BYTES:
                if preview:
                    raise _PreviewScanLimitError
                raise ValueError("原始交付记录或质量证据超过读取限额")
            if statuses and classify_record_quality(evidence) not in statuses:
                continue
            yield _projected_row(_row(data), _row(evidence) if evidence and privacy.enabled else None,
                                 selection, privacy, redactions, preview=preview, comparable=comparable)


def preview_bundle(
    database: Path, run_id: str, view: DeliveryView, *, limit: int = 20, offset: int = 0,
    privacy: DeliveryPrivacy | None = None,
) -> dict[str, Any]:
    """Preview a bounded prefix after applying exactly the same filter as delivery."""
    if type(limit) is not int or not 1 <= limit <= _MAX_PREVIEW_LIMIT or type(offset) is not int or offset < 0:
        raise ValueError("预览数量须为 1–100，偏移量须为非负整数")
    rows: list[dict[str, Any]] = []
    reason: str | None = None
    with _delivery_run(database, run_id) as (conn, receipt):
        projected = _projected_rows(conn, run_id, view.selection, view.quality,
                                    privacy=privacy or DeliveryPrivacy(), preview=True)
        with closing(projected):
            try:
                for row, _ in islice(projected, min(offset, _MAX_PREVIEW_SCAN_ROWS), None):
                    if len(rows) == limit:
                        reason = "limit"
                        break
                    rows.append(row)
            except _PreviewScanLimitError:
                reason = "scan_budget"
    return {"view": view.to_dict(), "run": receipt, "rows": rows, "truncated": reason is not None,
            "truncation_reason": reason}


def create_bundle(
    database: Path, target: Path, run_id: str, fields: Iterable[str] | None = None, *,
    view: DeliveryView | None = None, privacy: DeliveryPrivacy | None = None,
) -> dict[str, Any]:
    """Read a consistent SQLite snapshot and publish without replacing user files."""
    if (fields is None) == (view is None):
        raise ValueError("请在交付字段与已保存的交付视图中选择一种")
    selection = view.selection if view is not None else tuple((field,) for field in field_names(fields or ()))
    profile = "omnicrawler-delivery-v2" if view is not None and view.field_paths else "omnicrawler-delivery-v1"
    quality = view.quality if view is not None else ()
    policy = privacy or DeliveryPrivacy()
    redactions: Counter[str] = Counter()
    if policy.enabled:
        profile = "omnicrawler-delivery-v3"
    from ..pipeline_ops.record_batch_delivery import require_bundle_seal

    with _delivery_run(database, run_id) as (conn, receipt):
        require_bundle_seal(conn, run_id, receipt["status"])
        rows = _projected_rows(conn, run_id, selection, quality, privacy=policy, redactions=redactions)
        with closing(rows), _new_delivery_target(target) as (_, stream):
            return _write_delivery(stream, rows, selection, profile, receipt, policy, redactions)


@contextmanager
def _new_delivery_target(target: Path) -> Iterator[tuple[Path, IO[bytes]]]:
    """Write through the handle we created; publish exclusively, never unlink a replacement."""
    directory = target.parent.resolve(strict=True)
    destination = directory / target.name
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(target)
    staging = NamedTemporaryFile(dir=directory, prefix=".delivery-", suffix=".zip", delete=False)
    temporary = Path(staging.name)
    original = os.fstat(staging.fileno())

    def ours() -> bool:
        try:
            # One non-following stat, not a check-then-stat pair. If another
            # writer moved it, never let cleanup mask the original error.
            return (temporary.parent == directory and directory.resolve(strict=True) == directory
                    and os.path.samestat(original, temporary.stat(follow_symlinks=False)))
        except OSError:
            return False

    try:
        with staging:
            yield temporary, staging.file
        if not ours() or target.parent.resolve(strict=True) != directory:
            raise ValueError("交付暂存路径或目标目录已变化")
        if os.name == "nt":
            temporary.rename(destination)
        else:
            os.link(temporary, destination)
    finally:
        if ours():
            temporary.unlink(missing_ok=True)


def _write_delivery(
    stream: IO[bytes], rows: Iterable[tuple[dict[str, Any], bytes]], selection: tuple[tuple[str, ...], ...],
    profile: str, receipt: dict[str, str], policy: DeliveryPrivacy, redactions: Counter[str],
) -> dict[str, Any]:
    """Both ordinary and revision handoffs use the same two-member writer."""
    with ZipFile(stream, "w", ZIP_STORED) as bundle:
        with bundle.open(_RECORDS, "w") as destination:
            def records() -> Iterator[tuple[dict[str, Any], bytes]]:
                for row, line in rows:
                    yield row, line
                    destination.write(line)

            # The projection already validated input and encoded canonical JSONL.
            # Do not decode the writer's own output again for profiling.
            resource = _profile_entries(records(), selection)
        manifest: dict[str, Any] = {"profile": profile, "run": receipt, "resources": [resource]}
        if policy.enabled:
            manifest["privacy"] = {"policy_sha256": policy.fingerprint(), "counts": dict(redactions)}
        manifest_bytes = json_text(manifest).encode("utf-8")
        if len(manifest_bytes) > _MAX_MANIFEST:
            raise ValueError("交付清单超过大小限制")
        bundle.writestr(_MANIFEST, manifest_bytes)
    return manifest


@contextmanager
def _open_delivery_archive(path: Path) -> Iterator[ZipFile]:
    """Bound the directory before ZipFile builds an index of its entries."""
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        if not _ZIP_FOOTER.size <= size <= _MAX_BYTES + _MAX_MANIFEST + 2 * _MAX_DIRECTORY:
            raise ValueError("交付包文件大小无效或超过验证限额")
        stream.seek(-_ZIP_FOOTER.size, os.SEEK_END)
        marker, volume, central_volume, local_count, count, central_size, offset, comment = (
            _ZIP_FOOTER.unpack(stream.read(_ZIP_FOOTER.size))
        )
        if (
            marker != b"PK\x05\x06" or volume or central_volume or comment
            or local_count != 2 or count != 2 or not 0 < central_size <= _MAX_DIRECTORY
            or offset + central_size + _ZIP_FOOTER.size != size
        ):
            raise ValueError("交付包目录无效；只支持应用生成的双文件归档")
        with ZipFile(stream) as bundle:
            yield bundle


def verify_bundle(path: Path) -> dict[str, Any]:
    """Verify declared members and observed rows without extracting files."""
    with _open_delivery_archive(path) as bundle:
        if sorted(bundle.namelist()) != sorted([_MANIFEST, _RECORDS]):
            raise ValueError("交付包包含未知、缺失或重复的成员")
        if bundle.getinfo(_MANIFEST).file_size > _MAX_MANIFEST or bundle.getinfo(_RECORDS).file_size > _MAX_BYTES:
            raise ValueError("交付包超过验证限额")
        manifest = _row(bundle.read(_MANIFEST))
        format_id = manifest.get("profile")
        expected_keys = {"profile", "run", "resources"}
        if format_id == "omnicrawler-delivery-v3":
            expected_keys.add("privacy")
        if set(manifest) != expected_keys or format_id not in (
            "omnicrawler-delivery-v1", "omnicrawler-delivery-v2", "omnicrawler-delivery-v3",
        ):
            raise ValueError("无法识别交付清单版本")
        if "privacy" in manifest:
            privacy = manifest["privacy"]
            if not isinstance(privacy, dict) or set(privacy) != {"policy_sha256", "counts"}:
                raise ValueError("交付清单脱敏回执无效")
            digest = privacy["policy_sha256"]
            if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                raise ValueError("交付清单脱敏策略摘要无效")
            counts = privacy["counts"]
            if not isinstance(counts, dict) or any(type(value) is not int or value < 0 for value in counts.values()):
                raise ValueError("交付清单脱敏计数无效")
        run = manifest["run"]
        if not isinstance(run, dict) or set(run) != {"id", "status", "coverage"} or not all(
            isinstance(value, str) for value in run.values()
        ):
            raise ValueError("交付包运行回执无效")
        expected_run = _run_receipt(run["status"], run["id"], None)
        if run["coverage"] not in {"partial", expected_run["coverage"]}:
            raise ValueError("交付包运行覆盖口径无效")
        resources = manifest["resources"]
        if not isinstance(resources, list) or len(resources) != 1 or not isinstance(resources[0], dict):
            raise ValueError("交付清单缺少结果资源")
        stored = resources[0]
        try:
            definitions = stored["schema"]["fields"]
            if format_id in {"omnicrawler-delivery-v2", "omnicrawler-delivery-v3"}:
                fields = validate_field_paths(
                    tuple(field["path"]) if isinstance(field.get("path"), list) else (field["name"],)
                    for field in definitions
                )
                if format_id == "omnicrawler-delivery-v2" and all(len(path) == 1 for path in fields):
                    raise ValueError("交付清单缺少子字段路径")
            else:
                fields = tuple((name,) for name in field_names(field["name"] for field in definitions))
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("交付清单缺少字段契约") from exc
        with bundle.open(_RECORDS) as source:
            actual = _profile(iter(lambda: source.readline(_MAX_ROW + 1), b""), fields)
        if json_text(actual) != json_text(stored):
            raise ValueError("文件哈希、行数或字段契约不匹配")
    result = {"ok": True, "run": run, "resource": actual, "authenticity_verified": False}
    if "privacy" in manifest:
        result["privacy"] = manifest["privacy"]
    return result
