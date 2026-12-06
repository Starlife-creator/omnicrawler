"""Small, offline data handoff: an explicit run, explicit fields and a checked JSONL."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from zipfile import ZIP_STORED, ZipFile

from ..core.utils import json_text

_MANIFEST = "datapackage.json"
_RECORDS = "records.jsonl"
_MAX_BYTES = 256 * 1024 * 1024
_MAX_ROW = 4 * 1024 * 1024
_MAX_MANIFEST = 512 * 1024
_TYPES = {type(None): "null", bool: "boolean", int: "integer", float: "number", str: "string",
          dict: "object", list: "array"}
_RUN_ID = re.compile(r"[a-zA-Z0-9_-]{1,80}")


def _field_names(fields: Iterable[str]) -> list[str]:
    names = list(fields)
    if not 1 <= len(names) <= 256 or any(
        not isinstance(name, str) or not name.strip() or len(name) > 200 for name in names
    ) or len(names) != len(set(names)):
        raise ValueError("必须指定 1–256 个不重复的字段名")
    return names


def _row(raw: str | bytes) -> dict[str, Any]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("交付记录必须是 JSON 对象")
    # Reject infinity/NaN even when it occurs inside a selected object or array.
    json_text(value)
    return value


def _profile(rows: Iterable[bytes], fields: list[str]) -> dict[str, Any]:
    types: dict[str, set[str]] = {field: set() for field in fields}
    present = dict.fromkeys(fields, 0)
    digest = hashlib.sha256()
    count = size = 0
    for line in rows:
        size += len(line)
        if len(line) > _MAX_ROW or size > _MAX_BYTES or not line.endswith(b"\n"):
            raise ValueError("交付内容超过限额或不是逐行 JSON")
        row = _row(line)
        if set(row) - types.keys():
            raise ValueError("结果存在未声明字段")
        for key, value in row.items():
            types[key].add(_TYPES[type(value)])
            present[key] += 1
        digest.update(line)
        count += 1
    return {"path": _RECORDS, "format": "jsonl", "bytes": size, "sha256": digest.hexdigest(), "rows": count,
            "schema": {"fields": [{"name": name, "observed_types": sorted(types[name]), "missing": count - present[name]}
                                  for name in fields]}}


def _run_receipt(status: str, run_id: str, summary_json: str | None) -> dict[str, str]:
    if not _RUN_ID.fullmatch(run_id) or status not in {"succeeded", "failed", "cancelled", "partial"}:
        raise ValueError("请指定已结束的运行")
    summary = json.loads(summary_json or "{}")
    if not isinstance(summary, dict):
        raise ValueError("运行回执无效")
    export = summary.get("export") or {}
    delivery = (export.get("delivery") or {}) if isinstance(export, dict) else {}
    frontier = summary.get("frontier") or {}
    incomplete = (
        status != "succeeded"
        or bool(summary.get("errors"))
        or isinstance(frontier, dict) and bool(frontier.get("pending") or frontier.get("failed"))
        or isinstance(delivery, dict) and bool(delivery.get("frontier_pending") or delivery.get("budget_exhausted"))
    )
    return {"id": run_id, "status": status, "coverage": "partial" if incomplete else "not_asserted"}


def create_bundle(database: Path, target: Path, run_id: str, fields: Iterable[str]) -> dict[str, Any]:
    """Read a consistent SQLite snapshot and publish without replacing user files."""
    names = _field_names(fields)
    if target.exists():
        raise FileExistsError(target)
    with NamedTemporaryFile(dir=target.parent, prefix=".delivery-", suffix=".zip", delete=False) as staging:
        temporary = Path(staging.name)
    try:
        uri = database.resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn, ZipFile(temporary, "w", ZIP_STORED) as bundle:
            conn.execute("BEGIN")
            stored = conn.execute("SELECT status, summary_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if stored is None:
                raise ValueError("找不到所选运行")
            receipt = _run_receipt(stored[0], run_id, stored[1])
            with bundle.open(_RECORDS, "w") as destination:
                def records() -> Iterable[bytes]:
                    for (data,) in conn.execute(
                        "SELECT data_json FROM records WHERE run_id=? ORDER BY created_at, record_id", (run_id,),
                    ):
                        selected = {key: value for key, value in _row(data).items() if key in names}
                        line = (json_text(selected) + "\n").encode("utf-8")
                        yield line
                        destination.write(line)

                resource = _profile(records(), names)
            manifest = {"profile": "omnicrawler-delivery-v1", "run": receipt, "resources": [resource]}
            bundle.writestr(_MANIFEST, json_text(manifest).encode("utf-8"))
        if os.name == "nt":
            temporary.rename(target)
        else:
            os.link(temporary, target)
        return manifest
    finally:
        temporary.unlink(missing_ok=True)


def verify_bundle(path: Path) -> dict[str, Any]:
    """Verify declared members and observed rows without extracting files."""
    with ZipFile(path) as bundle:
        if sorted(bundle.namelist()) != sorted([_MANIFEST, _RECORDS]):
            raise ValueError("交付包包含未知、缺失或重复的成员")
        if bundle.getinfo(_MANIFEST).file_size > _MAX_MANIFEST or bundle.getinfo(_RECORDS).file_size > _MAX_BYTES:
            raise ValueError("交付包超过验证限额")
        manifest = _row(bundle.read(_MANIFEST))
        if set(manifest) != {"profile", "run", "resources"} or manifest["profile"] != "omnicrawler-delivery-v1":
            raise ValueError("无法识别交付清单版本")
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
            fields = _field_names(field["name"] for field in stored["schema"]["fields"])
        except (KeyError, TypeError) as exc:
            raise ValueError("交付清单缺少字段契约") from exc
        with bundle.open(_RECORDS) as source:
            actual = _profile(iter(lambda: source.readline(_MAX_ROW + 1), b""), fields)
        if json_text(actual) != json_text(stored):
            raise ValueError("文件哈希、行数或字段契约不匹配")
    return {"ok": True, "run": run, "resource": actual, "authenticity_verified": False}
