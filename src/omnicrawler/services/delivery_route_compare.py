"""Compare explicitly selected fields of two closed route results without choosing a route."""

from __future__ import annotations

import hashlib
from contextlib import closing
from pathlib import Path
from typing import Any, TypedDict

from ..core.config import AppConfig
from ..core.utils import json_text
from ..quality.delivery_privacy import DeliveryPrivacy
from ..templates.capture import config_digest
from .delivery_bundle import _delivery_run, _PreviewScanLimitError, _projected_rows
from .delivery_views import DeliveryView, field_value, load_unique_json

RouteSource = tuple[AppConfig, str, DeliveryPrivacy]
_MAX_ROWS = 4_096
_MAX_DEFINITION = 64 * 1024


class _FieldTally(TypedDict):
    path: list[str]
    equal: int
    different: int
    unknown: int
    different_guard: int


def _selected(value: Any, view: DeliveryView) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(part, str) for part in value):
        raise ValueError("配对条件的字段须用命名视图里的路径数组")
    path = tuple(value)
    if path not in view.selection:
        raise ValueError("没有选择或授权对比这一字段")
    return path


def _scalar(value: Any) -> str | None:
    if type(value) not in (str, bool, int, float):
        return None
    if isinstance(value, str) and (not value.strip() or "[REDACTED" in value or "<redacted>" in value or len(value) > 4096):
        return None
    # Serialization preserves strict JSON types, including false versus 0.
    return json_text(value)


def _scan(source: RouteSource, view: DeliveryView, key: tuple[str, ...], columns: tuple[tuple[str, ...], ...]):
    config, run_id, policy = source
    database = config.workspace.resolve(strict=True) / "state.sqlite3"
    if database.resolve(strict=True) != database:
        raise ValueError("路线回执必须位于当前工作区内")
    records: dict[str, tuple[str | None, ...]] = {}
    duplicate: set[str] = set()
    digest = hashlib.sha256()
    unread_keys = 0
    truncated = False
    with _delivery_run(database, run_id) as (conn, receipt):
        if receipt["status"] != "succeeded":
            raise ValueError("配对必须明确选择两个成功结束的运行")
        check = conn.execute(
            """
            SELECT r.config_path, i.task_key, s.payload_json, EXISTS(
                SELECT 1 FROM export_commits e WHERE e.run_id=r.run_id AND e.exporter='default' AND e.status='succeeded'
            ), EXISTS(
                SELECT 1 FROM record_edits e JOIN records d ON d.record_id=e.record_id WHERE d.run_id=r.run_id
            )
            FROM runs r JOIN run_identities i ON i.run_id=r.run_id
            JOIN stage_checkpoints s ON s.run_id=r.run_id AND s.stage='setup' AND s.idempotency_key='setup'
                 AND s.status='succeeded'
            WHERE r.run_id=?
            """, (run_id,),
        ).fetchone()
        task_id = config.section("project").get("task_id")
        if (not check or not isinstance(task_id, str) or not task_id or check[0] != str(config.path)
                or check[1] != f"id:{task_id}" or not check[3] or check[4]
                or load_unique_json(check[2]).get("config_sha256") != config_digest(config)):
            raise ValueError("运行、原始配置和未人工改写的成功交付无法共同核对")
        comparable: set[tuple[str, ...]] = set()
        with closing(_projected_rows(conn, run_id, view.selection, view.quality, privacy=policy, preview=True,
                                     comparable=comparable)) as rows:
            try:
                for index, (row, line) in enumerate(rows, start=1):
                    if index > _MAX_ROWS:
                        truncated = True
                        break
                    digest.update(line)
                    identity = _scalar(field_value(row, key)) if key in comparable else None
                    if identity is None or len(identity) > 260:
                        unread_keys += 1
                        continue
                    if identity in duplicate:
                        continue
                    if identity in records:
                        duplicate.add(identity)
                        del records[identity]
                        continue
                    records[identity] = tuple(
                        _scalar(field_value(row, path)) if path in comparable else None for path in columns
                    )
            except _PreviewScanLimitError:
                truncated = True
    return records, duplicate, {"run": receipt, "unusable_keys": unread_keys,
                                "duplicate_keys": len(duplicate), "scan_truncated": truncated,
                                "projected_sha256": digest.hexdigest()}


def preview_routes(
    left: RouteSource, right: RouteSource, view: DeliveryView, definition: Path,
) -> dict[str, Any]:
    with definition.open("rb") as stream:
        raw = stream.read(_MAX_DEFINITION + 1)
    if len(raw) > _MAX_DEFINITION:
        raise ValueError("路线配对条件超过 64 KiB")
    spec = load_unique_json(raw.decode("utf-8-sig"))
    if (not isinstance(spec, dict) or set(spec) != {"version", "entity_path", "fields", "guards"}
            or type(spec.get("version")) is not int or spec["version"] != 1):
        raise ValueError("必须提供格式 1 的实体键、待核字段与口径字段")
    key = _selected(spec["entity_path"], view)
    fields: list[tuple[str, ...]] = []
    guards: list[tuple[str, ...]] = []
    for name, destination in (("fields", fields), ("guards", guards)):
        values = spec[name]
        if not isinstance(values, list) or not 1 <= len(values) <= 16:
            raise ValueError("待核字段与口径字段各须为 1–16 个")
        destination.extend(_selected(path, view) for path in values)
    all_paths = (*guards, *fields)
    if key in all_paths or len(set(all_paths)) != len(all_paths):
        raise ValueError("实体键、口径字段与待核字段必须各自独立")
    if left[0].workspace.resolve() == right[0].workspace.resolve() and left[1] == right[1]:
        raise ValueError("不能把同一个运行当成两条路线")
    a, ambiguous_a, meta_a = _scan(left, view, key, all_paths)
    b, ambiguous_b, meta_b = _scan(right, view, key, all_paths)
    ambiguous = ambiguous_a | ambiguous_b
    for identity in ambiguous:
        a.pop(identity, None)
        b.pop(identity, None)
    common, left_only, right_only = a.keys() & b.keys(), len(a.keys() - b.keys()), len(b.keys() - a.keys())
    count = len(guards)
    metrics: list[_FieldTally] = [{"path": list(path), "equal": 0, "different": 0, "unknown": 0, "different_guard": 0} for path in fields]
    for identity in common:
        before, after = a[identity], b[identity]
        context_left, context_right = before[:count], after[:count]
        for index, result in enumerate(metrics, start=count):
            if None in context_left or None in context_right or before[index] is None or after[index] is None:
                result["unknown"] += 1
            elif context_left != context_right:
                result["different_guard"] += 1
            elif before[index] == after[index]:
                result["equal"] += 1
            else:
                result["different"] += 1
    complete_pair = not (left_only or right_only or ambiguous or meta_a["unusable_keys"] or meta_b["unusable_keys"]
                         or meta_a["scan_truncated"] or meta_b["scan_truncated"]
                         or "partial" in (meta_a["run"]["coverage"], meta_b["run"]["coverage"]))
    return {
        "status": "route_pair_preview", "definition_sha256": hashlib.sha256(raw).hexdigest(),
        "left": meta_a, "right": meta_b, "matched_entities": len(common),
        "left_only": left_only, "right_only": right_only, "fields": metrics,
        "sample_equivalent": bool(common and complete_pair and all(item["equal"] == len(common) for item in metrics)),
        "network_requests": 0, "applied": False, "execution_authorized": False,
        "note": "只比较选中历史记录；即使选区相等也不授权换路，不证明整站覆盖或当前仍等价。",
    }
