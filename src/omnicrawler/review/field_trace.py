"""Classify an exported field's extraction trace, without opening external evidence."""

from __future__ import annotations

from dataclasses import dataclass
from math import copysign
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class FieldTrace:
    level: Literal["field", "history", "row", "missing", "conflict"]
    locator: str = ""
    source: str = ""
    matches: int = 0
    raw_value: Any = None
    clean_value: Any = None
    normalization: str = ""


def _same(left: Any, right: Any) -> bool:
    """Exact JSON identity, not semantic comparison: True is not 1, even inside arrays."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right, strict=True))
    if type(left) is float and left == 0.0 and right == 0.0:
        return copysign(1.0, left) == copysign(1.0, right)
    return bool(left == right)


def inspect_field(record: dict[str, Any], name: str, value: Any) -> FieldTrace:
    """Link only the current named value to its own trace. No trust in row-level claims."""
    row, conflict = FieldTrace("row"), FieldTrace("conflict")
    data, evidence = record.get("data"), record.get("evidence")
    if not isinstance(data, dict):
        return row
    if name not in data:
        return FieldTrace("missing")
    if not _same(value, data[name]):
        return conflict
    if not isinstance(evidence, dict) or not isinstance(trace := evidence.get(name), dict):
        return row

    provenance = evidence.get("_provenance", {})
    if not isinstance(provenance, dict):
        return conflict
    for key in ("run_id", "record_id"):
        expected = record.get(key)
        if not isinstance(expected, str) or not expected.strip():
            return row
        if any(key in item and item[key] != expected for item in (provenance, trace)):
            return conflict
    if trace.get("field_name", name) != name or trace.get("conflicts") or "error" in trace or trace.get("error_type"):
        return conflict
    quality = evidence.get("_quality")
    checks = quality.get("field_checks") if isinstance(quality, dict) else None
    check = checks.get(name) if isinstance(checks, dict) else None
    if isinstance(check, dict) and check.get("evidence") in (
        "unsupported", "conflict", "value_mismatch", "label_mismatch",
    ):
        return conflict

    source, matches = trace.get("source_url"), trace.get("matches")
    if not isinstance(source, str) or not source.strip() or type(matches) is not int or matches < 1:
        return row
    if source != record.get("source_url"):
        return conflict
    locators = [(key, v) for key in ("selector", "xpath", "path")
                if isinstance(v := trace.get(key), str) and v.strip()]
    if len(locators) != 1 or "raw_value" not in trace or "clean_value" not in trace:
        return row
    if trace.get("source") == "browser_response":
        # The page URL is not the response URL. Only one response locator is recorded.
        response = trace.get("response_url")
        if matches != 1 or not isinstance(response, str) or not response.strip():
            return row
        source = response

    raw, clean = trace["raw_value"], trace["clean_value"]
    normalizations = evidence.get("_normalization", {})
    if not isinstance(normalizations, dict):
        return conflict
    rule = ""
    if name in normalizations:
        note = normalizations[name]
        if not isinstance(note, dict) or "original" not in note or not _same(clean, note["original"]):
            return conflict
        rule = note.get("rule", "")
        if not isinstance(rule, str) or not rule.strip():
            return conflict
    elif not _same(clean, value):
        return conflict

    kind, location = locators[0]
    return FieldTrace("history" if rule or not _same(raw, clean) else "field",
                      f"{kind}: {location}", source, matches, raw, clean, rule)
