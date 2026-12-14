"""Bind a date-window comparison to selected evidence without claiming a cause."""

from __future__ import annotations

import hashlib
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

from ..core.utils import json_text
from ..quality.delivery_privacy import DeliveryPrivacy
from .delivery_bundle import _delivery_run, _PreviewScanLimitError, _projected_rows
from .delivery_views import DeliveryView, field_value, load_unique_json


def _date(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        result = date.fromisoformat(value)
    except ValueError:
        return None
    return result if result.isoformat() == value else None


def _window(value: Any) -> tuple[date, date]:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("日期窗口必须提供起止日期")
    start, end = (_date(x) for x in value)
    if start is None or end is None or start >= end:
        raise ValueError("日期窗口使用 YYYY-MM-DD，截止日不计入")
    return start, end


def _path(value: Any, view: DeliveryView) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(part, str) for part in value):
        raise ValueError("日期和实体键必须是视图中的字段路径")
    target = tuple(value)
    if target not in view.selection:
        raise ValueError("不能用视图未选字段编制趋势")
    return target


def preview_delivery_trend(
    database: Path, run_id: str, view: DeliveryView, definition: Path, *, privacy: DeliveryPrivacy,
) -> dict[str, Any]:
    """Compare observed distinct entities in two calendar date windows of one snapshot."""
    with definition.open("rb") as stream:
        raw = stream.read(64 * 1024 + 1)
    if len(raw) > 64 * 1024:
        raise ValueError("趋势条件文件超过 64 KiB")
    manifest = load_unique_json(raw.decode("utf-8-sig"))
    if (not isinstance(manifest, dict)
            or set(manifest) != {"version", "date_path", "entity_path", "previous", "current"}
            or type(manifest.get("version")) is not int or manifest["version"] != 1):
        raise ValueError("趋势条件须包含日期字段、实体字段和两个明确窗口")
    dates, keys = _path(manifest["date_path"], view), _path(manifest["entity_path"], view)
    if dates == keys:
        raise ValueError("日期字段与实体字段必须分别指定")
    previous, current = _window(manifest["previous"]), _window(manifest["current"])
    if previous[1] > current[0]:
        raise ValueError("对照窗口必须早于当前窗口且不重叠")

    members: list[dict[str, str | int]] = [{}, {}]
    contributing, unknown_date, unknown_entity = [0, 0], 0, [0, 0]
    evidence = hashlib.sha256()
    scanned = 0
    truncated = False
    comparable: set[tuple[str, ...]] = set()
    transformed_entity = False
    with _delivery_run(database, run_id) as (conn, receipt):
        if receipt["status"] != "succeeded":
            raise ValueError("趋势必须引用已成功的运行")
        with closing(_projected_rows(conn, run_id, view.selection, view.quality, privacy=privacy, preview=True,
                                     comparable=comparable)) as rows:
            try:
                for row, line in rows:
                    scanned += 1
                    evidence.update(line)
                    day = _date(field_value(row, dates))
                    if day is None:
                        unknown_date += 1
                        continue
                    index = 0 if previous[0] <= day < previous[1] else 1 if current[0] <= day < current[1] else None
                    if index is None:
                        continue
                    contributing[index] += 1
                    # A replacement can look like an ordinary ID, or collide with
                    # one. Only this row's selected in-window key affects the trend.
                    if keys not in comparable:
                        unknown_entity[index] += 1
                        transformed_entity = True
                        continue
                    entity = field_value(row, keys)
                    if (type(entity) not in (str, int) or isinstance(entity, str)
                            and (not entity.strip() or "[REDACTED:" in entity or entity == "<redacted>" or len(entity) > 512)):
                        unknown_entity[index] += 1
                        continue
                    members[index][json_text(entity)] = entity
            except _PreviewScanLimitError:
                truncated = True
    prior, latest = members
    can_compare = not (truncated or transformed_entity)
    unseen = sorted(prior.keys() - latest.keys()) if can_compare else []
    pct = round(100 * (len(latest) - len(prior)) / len(prior), 4) if prior and can_compare else None
    return {
        "status": "trend_preview", "run": receipt, "view": view.name,
        "date_semantics": "calendar_dates_end_exclusive",
        "definition_sha256": hashlib.sha256(raw).hexdigest(),
        "evidence_sha256": evidence.hexdigest(),
        "rows_scanned": scanned, "scan_truncated": truncated,
        "windows": {
            name: {"from": window[0].isoformat(), "before": window[1].isoformat(),
                   "observed_distinct_entities": len(members[index]), "contributing_rows": contributing[index],
                   "unknown_entity_rows": unknown_entity[index]}
            for index, (name, window) in enumerate((("previous", previous), ("current", current)))
        },
        "unknown_date_rows": unknown_date, "observed_change_pct": pct,
        "previous_entities_not_observed_in_current": {
            "count": len(unseen) if can_compare else None, "sample": [prior[key] for key in unseen[:100]],
        },
        "cause": "not_determined", "network_requests": 0, "applied": False,
    }
