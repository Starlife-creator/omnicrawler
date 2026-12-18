"""Infer one local binding from contrastive pairs before reviewing a separate event set."""
from __future__ import annotations

import hashlib
import re
from datetime import date
from typing import Any

from .column_preview import _digest
from .coverage_inputs import _read
from .delivery_views import load_unique_json
from .reference_transfer import _checks, _require, teach_reference

_ERRORS = (ValueError, TypeError, KeyError, OSError, RecursionError, OverflowError)
_Row = dict[str, Any]
_Successors = dict[tuple[str, str], dict[str, int]]


def _token(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\w[\w.:/-]{0,95}", value) is not None


def _document(path: str, digest: str, *, separate: bool = False) -> _Row:
    raw = _read(path, 256 * 1024)
    _require(hashlib.sha256(raw.encode()).hexdigest() == digest)
    doc = load_unique_json(raw)
    sections = {"originals", "updates"} if separate else {"pairs"}
    _require(isinstance(doc, dict) and set(doc) == {"site", "family"} | sections)
    _require(_token(doc["site"]) and _token(doc["family"]))
    return dict(doc)


def _validate_pairs(doc: _Row, *, labeled: bool, nested: bool = False) -> None:
    rows = doc["pairs"]
    _require(isinstance(rows, list) and 1 <= len(rows) <= 128)
    originals: dict[str, Any] = {}
    later: set[str] = set()
    keys = {"original_id", "later_id", "original", "later"}
    if labeled:
        keys.add("label")
    for row in rows:
        _require(isinstance(row, dict) and set(row) == keys)
        a, b = row["original_id"], row["later_id"]
        _require(_token(a) and _token(b) and b not in later)
        _require(originals.setdefault(a, row["original"]) == row["original"])
        later.add(b)
        if nested:
            continue
        for side in ("original", "later"):
            fields = row[side]
            _require(isinstance(fields, dict) and 1 <= len(fields) <= 12 and fields.keys() == rows[0][side].keys())
            for name, value in fields.items():
                _require(re.fullmatch(r"[\w-]{1,48}", name) is not None)
                _require(name.casefold() not in {"label", "applies", "ground_truth", "expected"})
                _require(value is None or isinstance(value, str) and len(value) <= 128)
    _require(later.isdisjoint(originals))


def _material(path: str, digest: str, *, labeled: bool) -> _Row:
    doc = _document(path, digest)
    _validate_pairs(doc, labeled=labeled)
    return doc


def _calendar_day(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _later(a: Any, b: Any) -> bool | None:
    start, end = _calendar_day(a), _calendar_day(b)
    return None if start is None or end is None else start < end


def _infer(rows: list[_Row], required: set[str]) -> _Row:
    labels = [r["label"] for r in rows]
    if set(labels) != required | {"match"} or len({r["original_id"] for r in rows if r["label"] == "match"}) < 2:
        return {"status": "needs_binding", "ask": "two_distinct_matches_and_four_controls",
                "missing": sorted((required | {"match"}) - set(labels))}
    candidates: dict[str, list[str]] = {k: [] for k in sorted(required)}
    for key in sorted(rows[0]["later"]):
        values = [r["later"][key] for r in rows]
        if not all(_token(v) for v in values):
            continue
        if all((r["original_id"] == r["later"][key]) == (r["label"] != "direct") for r in rows):
            candidates["direct"].append(key)
        if len(set(values)) == 2 and len({r["later"][key] for r in rows if r["label"] != "correction"}) == 1:
            positive = next(r["later"][key] for r in rows if r["label"] == "match")
            if all((r["later"][key] == positive) == (r["label"] != "correction") for r in rows):
                candidates["correction"].append(key)
        for base in sorted(rows[0]["original"]):
            if not all(_token(r["original"][base]) for r in rows):
                continue
            if all((r["original"][base] == r["later"][key]) == (r["label"] != "scope") for r in rows):
                candidates["scope"].append(base + "/" + key)
            if all(_later(r["original"][base], r["later"][key]) == (r["label"] != "later") for r in rows):
                candidates["later"].append(base + "/" + key)
    missing = [k for k, options in candidates.items() if not options]
    ambiguous = {k: v for k, v in candidates.items() if len(v) > 1}
    if missing or ambiguous:
        return {"status": "needs_binding", "missing": missing, "ambiguous": ambiguous,
                "ask": "contrast_differing_fields" if ambiguous else "check_relation_applicability"}
    binding = {k: v[0] for k, v in candidates.items()}
    if (len({v.split("/")[-1] for v in binding.values()}) != 4
            or binding["scope"].split("/")[0] == binding["later"].split("/")[0]):
        return {"status": "needs_binding", "ask": "independent_fields"}
    return {"binding": binding}


def _review(row: _Row, position: int, binding: dict[str, str], codes: dict[str, bool], required: set[str],
            *, candidate_groups: _Successors, original_position: int | None = None) -> _Row:
    a, b = row["original"], row["later"]
    scope, part = binding["scope"].split("/")
    start, end = binding["later"].split("/")
    ref, event = binding["direct"], binding["correction"]
    prefix = f"/pairs/{position}/"
    if original_position is None:
        left, right = prefix + "original/", prefix + "later/"
        evidence = {"original_id": prefix + "original_id", "later_id": prefix + "later_id"}
    else:
        left, right = f"/originals/{original_position}/fields/", f"/updates/{position}/fields/"
        evidence = {"original_id": f"/originals/{original_position}/id", "later_id": f"/updates/{position}/id"}
    evidence.update(direct=right + ref, correction=right + event, original_scope=left + scope,
                    later_scope=right + part, original_date=left + start, later_date=right + end)
    slot = position + 1
    result = {"slot": slot, "pair_sha256": _digest(row), "locators": evidence}
    if (not all(_token(v) for v in (a[scope], b[part], b[ref])) or b[event] not in codes
            or _later(a[start], b[end]) is None or b[ref] == row["later_id"]):
        return {**result, "status": "unknown", "reason": "unverified_value"}
    passed = _checks((row["original_id"],), (b[ref],), codes[b[event]], a[scope] == b[part], a[start], b[end])
    failed = sorted(required - passed)
    if not failed:
        # Exact same admitted original and scope, not a guess based on dates or titles.
        group = candidate_groups.setdefault((row["original_id"], a[scope]), {})
        group.setdefault(row["later_id"], slot)
    return {**result, "status": "excluded" if failed else "candidate", "failed": failed}


def _successor_advisory(candidate_groups: _Successors) -> _Row:
    """Expose affected review slots, never rank parallel descendants or print identities."""
    groups = sorted(sorted(rows.values()) for rows in candidate_groups.values() if len(rows) > 1)
    return {"competing_successor_groups": [{"review_slots": slots} for slots in groups]} if groups else {}


def _identities(rows: list[_Row], direct: str) -> set[str]:
    return {v.casefold() for row in rows for v in (row["original_id"], row["later_id"], row["later"][direct]) if v}


def _index(items: list[_Row], schema: _Row, scope: str, issued: str,
           forbidden: set[str]) -> dict[tuple[str, str | None], int]:
    _require(isinstance(items, list) and 1 <= len(items) <= 128)
    index: dict[tuple[str, str | None], int] = {}
    dates: dict[str, str | None] = {}
    for pos, item in enumerate(items):
        _require(isinstance(item, dict) and set(item) == {"id", "fields"})
        key, fields = item["id"], item["fields"]
        _require(_token(key) and key.casefold() not in forbidden)
        _require(isinstance(fields, dict) and fields.keys() == schema.keys())
        _require(all(v is None or isinstance(v, str) and len(v) <= 128 for v in fields.values()))
        _require(dates.setdefault(key, fields[issued]) == fields[issued])
        identity = (key, fields[scope])
        _require(identity not in index)
        index[identity] = pos
    return index


def _join(batch: _Row, schema: _Row, forbidden: set[str], binding: dict[str, str],
          codes: dict[str, bool], required: set[str], candidate_groups: _Successors) -> list[_Row]:
    scope, part = binding["scope"].split("/")
    start, end = binding["later"].split("/")
    ref = binding["direct"]
    originals, updates = batch["originals"], batch["updates"]
    index = _index(originals, schema["original"], scope, start, forbidden)
    _index(updates, schema["later"], part, end, forbidden)
    known = {item["id"] for item in originals}
    update_ids = {item["id"] for item in updates}
    _require(known.isdisjoint(update_ids))
    reviews = []
    for pos, item in enumerate(updates):
        fields = item["fields"]
        parent, section = fields[ref], fields[part]
        _require(not parent or parent.casefold() not in forbidden)
        found = index.get((parent, section))
        if not _token(parent) or not _token(section):
            reason = "unverified_value"
        elif parent in update_ids:
            reason = "not_a_direct_original"
        elif found is None:
            reason = "scope_not_found" if parent in known else "original_not_found"
        else:
            row = {"original_id": parent, "later_id": item["id"],
                   "original": originals[found]["fields"], "later": fields}
            reviews.append(_review(row, pos, binding, codes, required, candidate_groups=candidate_groups, original_position=found))
            continue
        prefix = f"/updates/{pos}/"
        reviews.append({"slot": pos + 1, "status": "unknown", "reason": reason, "update_sha256": _digest(item),
                        "locators": {"later_id": prefix + "id", "direct": prefix + "fields/" + ref,
                                     "later_scope": prefix + "fields/" + part}})
    return reviews


def transfer_pairs(examples: str, examples_sha256: str, calibration: str, calibration_sha256: str,
                   holdout: str, holdout_sha256: str, *, auto_pair: bool = False) -> _Row:
    source_ids: set[str] = set()
    lesson = teach_reference(examples, examples_sha256, source_ids=source_ids)
    if "method" not in lesson:
        return lesson
    base = {**lesson, "applied": False, "published": False, "source_identity_authenticated": False}
    required = set(lesson["method"]["requires"])
    try:
        training = _material(calibration, calibration_sha256, labeled=True)
        rows = training["pairs"]
        fit = _infer(rows, required)
        if "binding" not in fit:
            return {**base, **fit}
        binding = fit["binding"]
        ids = _identities(rows, binding["direct"])
        _require(ids.isdisjoint(source_ids))
        codes = {r["later"][binding["correction"]]: r["label"] != "correction" for r in rows}
        frozen = {"version": "paired-reference-v1", "calibration_sha256": calibration_sha256, "binding": binding}
        stamp = _digest({**frozen, **lesson, "codes": codes})
    except _ERRORS:
        return {**base, "status": "unverified", "reason": "calibration_unverified"}
    candidate_groups: _Successors = {}
    try:
        batch = (_document(holdout, holdout_sha256, separate=True) if auto_pair
                 else _material(holdout, holdout_sha256, labeled=False))
        _require(all(training[k] == batch[k] for k in ("site", "family")))
        if auto_pair:
            reviews = _join(batch, rows[0], ids | source_ids, binding, codes, required, candidate_groups)
            base["pairing"] = "exact-reference-scope-v1"
        else:
            pending = batch["pairs"]
            _require(all(rows[0][k].keys() == pending[0][k].keys() for k in ("original", "later")))
            _require((ids | source_ids).isdisjoint(_identities(pending, binding["direct"])))
            reviews = [_review(r, i, binding, codes, required, candidate_groups=candidate_groups) for i, r in enumerate(pending)]
    except _ERRORS:
        return {**base, "status": "unverified", "reason": "holdout_unverified_or_overlapping"}
    counts = {kind: sum(r["status"] == kind for r in reviews) for kind in ("candidate", "excluded", "unknown")}
    return {**base, **frozen, "binding_sha256": stamp, "holdout_sha256": holdout_sha256,
            "status": "review", "counts": counts, "reviews": reviews, **_successor_advisory(candidate_groups)}
