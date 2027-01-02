"""Read approved Crossref work-list pages and locate direct correction evidence offline."""
from __future__ import annotations

import hashlib
import re
from calendar import monthrange
from collections import Counter
from datetime import date
from typing import Any

from .coverage_inputs import _read
from .delivery_views import load_unique_json
from .reference_transfer import _checks, _doi, teach_reference

_Row = dict[str, Any]
_Errors = (ValueError, TypeError, KeyError, OverflowError, RecursionError)


def _pages(files: list[list[str]]) -> list[tuple[_Row, _Row]]:
    if not 1 <= len(files) <= 8:
        raise ValueError
    result: list[tuple[_Row, _Row]] = []
    for page, (path, sha) in enumerate(files, 1):
        raw = _read(path, 512 * 1024)
        if hashlib.sha256(raw.encode()).hexdigest() != sha:
            raise ValueError
        doc = load_unique_json(raw)
        if (not isinstance(doc, dict) or doc["status"] != "ok" or doc["message-type"] != "work-list"
                or doc["message-version"] != "1.0.0" or not isinstance(doc["message"], dict)):
            raise ValueError
        items = doc["message"]["items"]
        total = doc["message"]["total-results"]
        if not isinstance(items, list) or type(total) is not int or not 0 < len(items) <= min(total, 128 - len(result)):
            raise ValueError
        for i, row in enumerate(items):
            if not isinstance(row, dict):
                raise ValueError
            result.append((row, {"page": page, "sha256": sha, "pointer": f"/message/items/{i}"}))
    return result


def _identity(row: _Row) -> str | None:
    try:
        return _doi(row["DOI"])
    except _Errors:
        return None


def _date_range(row: _Row) -> tuple[date, date]:
    parts = row["published"]["date-parts"]
    if (not isinstance(parts, list) or len(parts) != 1 or not isinstance(parts[0], list)
            or not 1 <= len(parts[0]) <= 3 or not all(type(n) is int for n in parts[0])):
        raise ValueError
    values = parts[0]
    if len(values) == 1:
        return date(values[0], 1, 1), date(values[0], 12, 31)
    if len(values) == 2:
        return date(values[0], values[1], 1), date(values[0], values[1], monthrange(values[0], values[1])[1])
    return date(values[0], values[1], values[2]), date(values[0], values[1], values[2])


def _published(row: _Row) -> str:
    return _date_range(row)[0].isoformat()


def _serials(row: _Row) -> set[str]:
    values = row["ISSN"]
    if not isinstance(values, list) or not 1 <= len(values) <= 8:
        raise ValueError
    for value in values:
        if not isinstance(value, str) or not re.fullmatch("[0-9]{4}-[0-9]{3}[0-9X]", value):
            raise ValueError
        digits = value.replace("-", "")
        if sum((8 - i) * (10 if digit == "X" else int(digit)) for i, digit in enumerate(digits)) % 11:
            raise ValueError
    return set(values)


def _assess(row: _Row, index: dict[str, list[tuple[_Row, _Row]]], seen: Counter[str | None],
            teaching: set[str], required: set[str]) -> _Row:
    def unknown(reason: str) -> _Row:
        return {"status": "unknown", "reason": reason}

    key = _identity(row)
    if not key:
        return unknown("invalid_update_doi")
    if seen[key] > 1:
        return unknown("duplicate_update")
    if key in teaching:
        return unknown("teaching_overlap")
    try:
        after_range = _date_range(row)
        after = after_range[0].isoformat()
    except _Errors:
        return unknown("update_date_unverified")
    links = row.get("update-to")
    if not isinstance(links, list) or not 1 <= len(links) <= 16:
        return unknown("missing_or_excess_links")
    try:
        for item in links:
            if (not isinstance(item, dict) or not isinstance(item.get("type"), str)
                    or item.get("source") not in ("publisher", "retraction-watch")):
                return unknown("malformed_assertion")
            label = item.get("label")
            if label is not None and (not isinstance(label, str) or label.strip().lower().replace(" ", "_") != item["type"]):
                return unknown("conflicting_label")
        assertions = {(_doi(item["DOI"]), item["type"]) for item in links}
        if len(assertions) != 1:
            return unknown("conflicting_assertions")
        if not any(item["source"] == "publisher" for item in links):
            return unknown("no_publisher_assertion")
    except _Errors:
        return unknown("malformed_assertion")
    parent, kind = next(iter(assertions))
    if key == parent:
        return unknown("self_reference")
    if parent in teaching:
        return unknown("teaching_overlap")
    if kind not in {"correction", "erratum", "retraction", "withdrawal"}:
        return unknown("unsupported_event")
    if parent not in index:
        return unknown("original_not_found")
    if len(index[parent]) != 1:
        return unknown("duplicate_original")
    original, pointer = index[parent][0]
    try:
        before_range = _date_range(original)
        before = before_range[0].isoformat()
    except _Errors:
        return unknown("original_date_unverified")
    try:
        same_serial = bool(_serials(row) & _serials(original))
    except _Errors:
        return unknown("invalid_serial")
    # Partial dates: only a strictly-later earliest update date proves "later".
    passed = _checks((_doi(original["DOI"]),), (parent,), kind in {"correction", "erratum"},
                     same_serial, before, after)
    if after_range[0] <= before_range[1]:
        passed.discard("later")
    failed = required - passed
    if failed - {"correction"}:
        return {**unknown("date_or_scope_unverified"), "failed": sorted(failed), "original": pointer}
    return {"status": "excluded" if failed else "candidate", "event": kind,
            "reason": "not_correction" if failed else "direct_correction", "original": pointer,
            "assertions": len(links), "original_day": before, "update_day": after}


def transfer_crossref(examples: str, examples_sha256: str, parents: list[list[str]], updates: list[list[str]]) -> _Row:
    """Trust only explicit direct publisher assertions inside the supplied snapshot."""
    ids: set[str] = set()
    lesson = teach_reference(examples, examples_sha256, source_ids=ids)
    if "method" not in lesson:
        return lesson
    base = {**lesson, "applied": False, "published": False, "source_identity_authenticated": False,
            "target_binding": "crossref-work-list-v1", "scope": "supplied_pages_only"}
    index: dict[str, list[tuple[_Row, _Row]]] = {}
    try:
        for original, pointer in _pages(parents):
            identity = _doi(original["DOI"])
            index.setdefault(identity, []).append((original, pointer))
        entries = _pages(updates)
    except (OSError, *_Errors):
        return {**base, "status": "unverified", "reason": "archive_unverified"}
    seen = Counter(_identity(row) for row, _ in entries)
    required = set(lesson["method"]["requires"])
    reviews = [{"update": pointer, **_assess(row, index, seen, ids, required)} for row, pointer in entries]
    counts = Counter(item["status"] for item in reviews)
    return {**base, "status": "review", "parent_pages": [sha for _, sha in parents],
            "counts": {k: counts[k] for k in ("candidate", "excluded", "unknown")}, "reviews": reviews}
