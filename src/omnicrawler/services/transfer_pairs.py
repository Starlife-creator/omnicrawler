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


def _token(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"\w[\w.:/-]{0,95}", value) is not None


def _material(path: str, digest: str, *, labeled: bool) -> _Row:
    raw = _read(path, 256 * 1024)
    _require(hashlib.sha256(raw.encode()).hexdigest() == digest)
    doc = load_unique_json(raw)
    _require(isinstance(doc, dict) and set(doc) == {"site", "family", "pairs"})
    _require(_token(doc["site"]) and _token(doc["family"]))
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
        for side in ("original", "later"):
            fields = row[side]
            _require(isinstance(fields, dict) and 1 <= len(fields) <= 12 and fields.keys() == rows[0][side].keys())
            for name, value in fields.items():
                _require(re.fullmatch(r"[\w-]{1,48}", name) is not None)
                _require(name.casefold() not in {"label", "applies", "ground_truth", "expected"})
                _require(value is None or isinstance(value, str) and len(value) <= 128)
    _require(later.isdisjoint(originals))
    return dict(doc)


def _later(a: Any, b: Any) -> bool | None:
    try:
        start, end = date.fromisoformat(a), date.fromisoformat(b)
        if start.isoformat() == a and end.isoformat() == b:
            return start < end
    except (ValueError, TypeError):
        pass
    return None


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


def _review(row: _Row, position: int, binding: dict[str, str], codes: dict[str, bool], required: set[str]) -> _Row:
    a, b = row["original"], row["later"]
    scope, part = binding["scope"].split("/")
    start, end = binding["later"].split("/")
    ref, event = binding["direct"], binding["correction"]
    prefix = f"/pairs/{position}/"
    evidence = {"original_id": prefix + "original_id", "later_id": prefix + "later_id",
                "direct": prefix + "later/" + ref, "correction": prefix + "later/" + event,
                "original_scope": prefix + "original/" + scope, "later_scope": prefix + "later/" + part,
                "original_date": prefix + "original/" + start, "later_date": prefix + "later/" + end}
    result = {"slot": position + 1, "pair_sha256": _digest(row), "locators": evidence}
    if (not all(_token(v) for v in (a[scope], b[part], b[ref])) or b[event] not in codes
            or _later(a[start], b[end]) is None or b[ref] == row["later_id"]):
        return {**result, "status": "unknown", "reason": "unverified_value"}
    passed = _checks((row["original_id"],), (b[ref],), codes[b[event]], a[scope] == b[part], a[start], b[end])
    failed = sorted(required - passed)
    return {**result, "status": "excluded" if failed else "candidate", "failed": failed}


def _identities(rows: list[_Row], direct: str) -> set[str]:
    return {v.casefold() for row in rows for v in (row["original_id"], row["later_id"], row["later"][direct]) if v}


def transfer_pairs(examples: str, examples_sha256: str, calibration: str, calibration_sha256: str,
                   holdout: str, holdout_sha256: str) -> _Row:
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
    try:
        batch = _material(holdout, holdout_sha256, labeled=False)
        _require(all(training[k] == batch[k] for k in ("site", "family")))
        pending = batch["pairs"]
        _require(all(rows[0][k].keys() == pending[0][k].keys() for k in ("original", "later")))
        _require((ids | source_ids).isdisjoint(_identities(pending, binding["direct"])))
    except _ERRORS:
        return {**base, "status": "unverified", "reason": "holdout_unverified_or_overlapping"}
    reviews = [_review(r, i, binding, codes, required) for i, r in enumerate(pending)]
    counts = {kind: sum(r["status"] == kind for r in reviews) for kind in ("candidate", "excluded", "unknown")}
    return {**base, **frozen, "binding_sha256": stamp, "holdout_sha256": holdout_sha256,
            "status": "review", "counts": counts, "reviews": reviews}
