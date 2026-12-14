"""Evaluate caller-selected age limits on already verified field observations."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..state.field_observations import field_instant

_MAX_TTL_SECONDS = 10 * 366 * 24 * 3600


def _aware_time(value: str) -> datetime:
    try:
        if "T" not in value:
            raise ValueError
        return field_instant(value)
    except (ValueError, OverflowError):
        raise ValueError("请提供带时区的 ISO 时间") from None


def freshness_policy(rules: list[str], as_of: str | None) -> tuple[datetime, dict[str, int]]:
    if not 1 <= len(rules) <= 64 or not as_of:
        raise ValueError("需要 1–64 个 --field-ttl 字段=秒 和一个 --freshness-at 时间")
    normalized = {}
    for rule in rules:
        name, separator, value = rule.rpartition("=")
        if (not separator or not name or len(name) > 120 or name.strip() != name or not name.isprintable()
                or name in normalized or not value.isascii() or not value.isdecimal() or len(value) > 9):
            raise ValueError("新鲜度规则格式为唯一的字段名=秒")
        limit = int(value)
        if not 0 < limit <= _MAX_TTL_SECONDS:
            raise ValueError("字段有效秒数必须大于零且不超过十年")
        normalized[name] = limit
    return _aware_time(as_of), normalized


def field_freshness(clock_rows: list[dict[str, Any]], *, as_of: datetime, rules: dict[str, int]) -> dict[str, Any]:
    rows = []
    for clock in clock_rows:
        clocks = clock.get("fields", {}) if clock.get("status") == "verified" else {}
        fields = {}
        for name, limit in rules.items():
            entry = {"status": "unknown", "ttl_seconds": limit}
            proof = clocks.get(name, {})
            if proof.get("presence") == "absent":
                entry.update(status="missing", presence="absent")
            elif proof.get("presence") in ("null", "value") and isinstance(proof.get("last_observed_200_at"), str):
                try:
                    observed = _aware_time(proof["last_observed_200_at"])
                    age = (as_of - observed).total_seconds()
                except (ValueError, OverflowError):
                    age = -1
                if age >= 0:
                    entry.update(status="fresh" if age <= limit else "stale", presence=proof["presence"],
                                 age_seconds=age, observed_200_at=proof["last_observed_200_at"])
            fields[name] = entry
        rows.append({"identity": clock["identity"], "fields": fields})
    return {"as_of": as_of.isoformat(), "rows": rows, "age_basis": "verified_200_observation",
            "note": "304 不刷新字段时效。缺失是所选对比结果；时点只用于衡量年龄，不重建历史，不表示值已核准。"}
