"""Compare local conditional branches over one authorized delivery snapshot."""

from __future__ import annotations

import hashlib
import math
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.utils import json_text
from ..quality.delivery_privacy import DeliveryPrivacy
from .delivery_bundle import _delivery_run, _PreviewScanLimitError, _projected_rows
from .delivery_views import _MISSING, DeliveryView, _view_name, field_value, load_unique_json


@dataclass(frozen=True, slots=True)
class _Condition:
    path: tuple[str, ...]
    op: str
    value: Any = None


def _branches(raw: bytes, view: DeliveryView) -> dict[str, tuple[_Condition, ...]]:
    manifest = load_unique_json(raw.decode("utf-8-sig"))
    if (not isinstance(manifest, dict) or set(manifest) != {"version", "branches"}
            or type(manifest.get("version")) is not int or manifest["version"] != 1
            or not isinstance(manifest["branches"], list) or not 1 <= len(manifest["branches"]) <= 8):
        raise ValueError("分支条件必须为格式 1，且包含 1–8 个分支")
    allowed = set(view.selection)
    branches: dict[str, tuple[_Condition, ...]] = {}
    names: set[str] = set()
    for branch in manifest["branches"]:
        if (not isinstance(branch, dict) or set(branch) != {"name", "conditions"}
                or not isinstance(branch["conditions"], list) or len(branch["conditions"]) > 8):
            raise ValueError("每个分支最多设置 8 个条件")
        name = _view_name(branch["name"])
        if name.casefold() in names:
            raise ValueError("分支名字不能重复")
        names.add(name.casefold())
        conditions: list[_Condition] = []
        for term in branch["conditions"]:
            if (not isinstance(term, dict) or not isinstance(term.get("path"), list)
                    or not all(isinstance(part, str) for part in term["path"])
                    or tuple(term["path"]) not in allowed or not isinstance(term.get("op"), str)):
                raise ValueError("分支只能按已选的视图字段筛选")
            path, op = tuple(term["path"]), term["op"]
            if op == "is_null" and set(term) == {"path", "op"}:
                conditions.append(_Condition(path, op))
                continue
            value = term.get("value")
            if (set(term) != {"path", "op", "value"} or op not in {"eq", "lte", "gte"}
                    or type(value) not in (str, bool, int, float)
                    or (isinstance(value, float) and not math.isfinite(value))
                    or (isinstance(value, str) and not 0 <= len(value) <= 512)
                    or (op != "eq" and type(value) not in (int, float))):
                raise ValueError("仅支持同类型等于、数值上下限或显式空值")
            conditions.append(_Condition(path, op, value))
        branches[name] = tuple(conditions)
    return branches


def _matches(row: dict[str, Any], conditions: tuple[_Condition, ...]) -> bool | None:
    unknown = False
    for condition in conditions:
        value = field_value(row, condition.path)
        if value is _MISSING or isinstance(value, str) and (value == "<redacted>" or "[REDACTED:" in value):
            unknown = True
        elif condition.op == "is_null":
            if value is not None:
                return False
        elif value is None:
            unknown = True
        elif condition.op == "eq":
            if type(value) is not type(condition.value):
                unknown = True
            elif value != condition.value:
                return False
        elif type(value) not in (int, float):
            unknown = True
        elif condition.op == "lte" and value > condition.value or condition.op == "gte" and value < condition.value:
            return False
    return None if unknown else True


def preview_delivery_branches(
    database: Path, run_id: str, view: DeliveryView, conditions: Path, *, privacy: DeliveryPrivacy,
) -> dict[str, Any]:
    """Evaluate every branch once per scoped row, without writing or fetching."""
    with conditions.open("rb") as stream:
        raw = stream.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise ValueError("分支文件超过 64 KiB")
    branches = _branches(raw, view)
    counts = {name: {"matched": 0, "excluded": 0, "unknown": 0} for name in branches}
    snapshot = hashlib.sha256()
    seen = 0
    truncated = False
    with _delivery_run(database, run_id) as (conn, receipt):
        if receipt["status"] != "succeeded":
            raise ValueError("分支预览要求成功的父运行")
        with closing(_projected_rows(conn, run_id, view.selection, view.quality, privacy=privacy, preview=True)) as rows:
            try:
                for row, line in rows:
                    seen += 1
                    snapshot.update(line)
                    for name, rules in branches.items():
                        match = _matches(row, rules)
                        counts[name]["matched" if match is True else "excluded" if match is False else "unknown"] += 1
            except _PreviewScanLimitError:
                truncated = True
    digest = snapshot.hexdigest()
    return {
        "status": "branch_preview", "parent_run": receipt, "view": view.name,
        "view_sha256": hashlib.sha256(json_text(view.to_dict()).encode()).hexdigest(),
        "conditions_sha256": hashlib.sha256(raw).hexdigest(),
        "projected_evidence_sha256": digest, "projected_rows_scanned": seen, "scan_truncated": truncated,
        "branches": counts, "network_requests": 0, "applied": False,
    }
