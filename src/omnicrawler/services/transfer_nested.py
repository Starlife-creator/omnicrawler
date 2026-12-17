"""Infer bounded nested record paths, then reuse the exact reference and scope join."""
from __future__ import annotations

import re
from datetime import date
from typing import Any

from .column_preview import _digest
from .reference_transfer import _require, teach_reference
from .transfer_pairs import (
    _ERRORS,
    _calendar_day,
    _document,
    _identities,
    _infer,
    _join,
    _successor_advisory,
    _Successors,
    _token,
    _validate_pairs,
)

_Row = dict[str, Any]


def _flatten(record: _Row) -> _Row:
    """Use distinct internal segments for object keys, singleton arrays and typed values."""
    _require(isinstance(record, dict))
    out: _Row = {}
    budget = 256

    def visit(value: Any, path: str, depth: int) -> None:
        nonlocal budget
        budget -= 1
        _require(depth <= 8 and budget >= 0)
        if isinstance(value, dict):
            for key, item in value.items():
                _require(re.fullmatch(r"[\w.-]{1,48}", key) is not None)
                _require(key.casefold() not in {"applies", "ground_truth", "expected"})
                # A display label must never serve as an answer or a learned discriminator.
                if key.casefold() != "label":
                    visit(item, path + "|" + key, depth + 1)
        elif isinstance(value, list):
            if len(value) == 1 and isinstance(value[0], (dict, list)):
                visit(value[0], path + "|#0", depth + 1)
            elif len(value) == 3 and all(type(n) is int for n in value):
                try:
                    out[path + "|@day"] = date(*value).isoformat()
                except (ValueError, OverflowError):
                    pass
            elif 1 <= len(value) <= 8 and all(_token(v) for v in value):
                out[path + "|@set"] = _digest(sorted(set(value)))
        elif isinstance(value, str) and len(value) <= 128:
            out[path] = value

    visit(record, "", 0)
    return out


def _pointer(key: str) -> str:
    return "/".join("0" if part == "#0" else part for part in key.split("|") if not part.startswith("@"))


def _paths(ids: dict[str, str], binding: dict[str, str]) -> dict[str, str]:
    scope, part = binding["scope"].split("/")
    start, end = binding["later"].split("/")
    _require(scope.endswith("|@set") == part.endswith("|@set"))
    _require(all("|@" not in binding[k] for k in ("direct", "correction")))
    return {**ids, "original_scope": scope, "later_scope": part, "original_date": start,
            "later_date": end, "direct": binding["direct"], "correction": binding["correction"]}


def _learn(rows: list[_Row], required: set[str]) -> _Row:
    identities = {}
    for side in ("original", "later"):
        identity = side + "_id"
        records = [_flatten(row[side]) for row in rows]
        common = set.intersection(*(set(item) for item in records))
        _require(len(common) <= 32)
        choices = sorted(k for k in common if "|@" not in k and all(
            record[k] == row[identity] for record, row in zip(records, rows, strict=True)))
        if len(choices) != 1:
            return {"status": "needs_binding", "ask": "distinct_document_ids",
                    "ambiguous": {identity: [_pointer(k) for k in choices]}}
        identities[identity] = choices[0]
        for row, record in zip(rows, records, strict=True):
            row[side] = {k: record[k] for k in common if k != choices[0]}
    fit = _infer(rows, required)
    if "binding" not in fit:
        for role, keys in fit.get("ambiguous", {}).items():
            fit["ambiguous"][role] = [" → ".join(_pointer(part) for part in k.split("/")) for k in keys]
        return fit
    return {**fit, "keys": _paths(identities, fit["binding"])}


def _project(batch: _Row, keys: dict[str, str]) -> tuple[_Row, _Row]:
    schema: _Row = {}
    projected: _Row = {}
    for side, group, roles in (
        ("original", "originals", ("original_scope", "original_date")),
        ("later", "updates", ("later_scope", "later_date", "direct", "correction")),
    ):
        records = batch[group]
        _require(isinstance(records, list) and 1 <= len(records) <= 128)
        schema[side] = {keys[k]: None for k in roles}
        projected[group] = []
        for record in records:
            flat = _flatten(record)
            fields = {key: flat.get(key) for key in schema[side]}
            projected[group].append({"id": flat[keys[side + "_id"]], "fields": fields})
    return projected, schema


def _locate(review: _Row, projected: _Row, paths: dict[str, str], codes: dict[str, bool]) -> None:
    pointers = {}
    unresolved = []
    for role, locator in review["locators"].items():
        _, group, offset, key = locator.split("/", 3)
        item = projected[group][int(offset)]
        value = item["id"] if key == "id" else item["fields"][key.removeprefix("fields/")]
        if value is None:
            unresolved.append(role)
            continue
        if role in {"original_date", "later_date"} and _calendar_day(value) is None:
            # The value is unusable as evidence, but its original pointer still helps repair it.
            unresolved.append(role)
        pointers[role] = "/" + group + "/" + offset + paths[role]
        if role == "correction" and value not in codes:
            review["reason"] = "unseen_event"
    if unresolved:
        review["unresolved_roles"] = sorted(unresolved)
    review["locators"] = pointers


def transfer_nested(examples: str, examples_sha256: str, calibration: str, calibration_sha256: str,
                    holdout: str, holdout_sha256: str) -> _Row:
    source_ids: set[str] = set()
    lesson = teach_reference(examples, examples_sha256, source_ids=source_ids)
    if "method" not in lesson:
        return lesson
    base = {**lesson, "applied": False, "published": False, "source_identity_authenticated": False}
    required = set(lesson["method"]["requires"])
    try:
        training = _document(calibration, calibration_sha256)
        _validate_pairs(training, labeled=True, nested=True)
        rows = training["pairs"]
        fit = _learn(rows, required)
        if "binding" not in fit:
            return {**base, **fit}
        binding, keys = fit["binding"], fit["keys"]
        ids = _identities(rows, binding["direct"])
        _require(ids.isdisjoint(source_ids))
        codes = {r["later"][binding["correction"]]: r["label"] != "correction" for r in rows}
        paths = {role: _pointer(k) for role, k in keys.items()}
        frozen = {"version": "nested-reference-v1", "calibration_sha256": calibration_sha256, "paths": paths}
        stamp = _digest({**frozen, **lesson, "keys": keys, "codes": codes})
    except _ERRORS:
        return {**base, "status": "unverified", "reason": "calibration_unverified"}
    candidate_groups: _Successors = {}
    try:
        batch = _document(holdout, holdout_sha256, separate=True)
        _require(all(training[k] == batch[k] for k in ("site", "family")))
        projected, schema = _project(batch, keys)
        reviews = _join(projected, schema, ids | source_ids, binding, codes, required, candidate_groups)
        for review in reviews:
            _locate(review, projected, paths, codes)
    except _ERRORS:
        return {**base, "status": "unverified", "reason": "holdout_unverified_or_overlapping"}
    counts = {kind: sum(r["status"] == kind for r in reviews) for kind in ("candidate", "excluded", "unknown")}
    return {**base, **frozen, "binding_sha256": stamp, "holdout_sha256": holdout_sha256,
            "status": "review", "counts": counts, "reviews": reviews, **_successor_advisory(candidate_groups)}
