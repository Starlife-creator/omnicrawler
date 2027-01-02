"""Contrastive teaching for direct corrections. Only predicates cross the domain boundary."""
from __future__ import annotations

import hashlib
import re
from datetime import date
from typing import Any

from .coverage_inputs import _read
from .delivery_views import load_unique_json
from .tender_lookup import lookup_tenders

_RULES = {"direct", "correction", "scope", "later"}


def _require(valid: bool) -> None:
    if not valid:
        raise ValueError("invalid lesson")


def _checks(original: tuple[str, ...], predecessor: tuple[str, ...], correction: bool,
            scope_matches: bool, before: str, after: str) -> set[str]:
    tests = {"direct": original == predecessor, "correction": correction, "scope": scope_matches,
             "later": date.fromisoformat(after) > date.fromisoformat(before)}
    return {key for key, passed in tests.items() if passed}


def _doi(value: str) -> str:
    _require(isinstance(value, str) and re.fullmatch(r"10\.[0-9]{4,9}/[a-zA-Z0-9._/()\-]{1,96}", value) is not None)
    _require(all(part not in {"", ".", ".."} for part in value.split("/")[1:]))
    return value.lower()


def _samples(raw: str) -> list[dict[str, Any]]:
    doc = load_unique_json(raw)
    _require(isinstance(doc, dict) and set(doc) == {"version", "examples"}
             and type(doc["version"]) is int and doc["version"] == 1)
    rows = doc["examples"]
    _require(isinstance(rows, list) and 1 <= len(rows) <= 64)
    fields = {"doi", "section", "published"}
    seen: set[str] = set()
    for row in rows:
        _require(isinstance(row, dict) and set(row) == {"original", "later", "applies"} and type(row["applies"]) is bool)
        a, b = row["original"], row["later"]
        _require(isinstance(a, dict) and set(a) == fields and isinstance(b, dict)
                 and set(b) == fields | {"kind", "links"} and b["kind"] in ("correction", "citation"))
        for record in (a, b):
            _require(re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", record["section"]) is not None)
            _require(date.fromisoformat(record["published"]).isoformat() == record["published"])
        identity = _doi(b["doi"])
        _require(identity != _doi(a["doi"]) and identity not in seen)
        seen.add(identity)
        links = b["links"]
        _require(isinstance(links, dict) and 1 <= len(links) <= 8
                 and links.keys() == rows[0]["later"]["links"].keys())
        for name, value in links.items():
            _require(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", name) is not None)
            _doi(value)
    return list(rows)


def _fit(rows: list[dict[str, Any]], field: str) -> set[str] | None:
    # Every required predicate must have a negative control that differs on that predicate alone.
    positives: list[set[str]] = []
    controls: list[set[str]] = []
    for row in rows:
        a, b = row["original"], row["later"]
        passed = _checks((_doi(a["doi"]),), (_doi(b["links"][field]),), b["kind"] == "correction",
                         a["section"] == b["section"], a["published"], b["published"])
        (positives if row["applies"] else controls).append(passed)
    required = {next(iter(_RULES - test)) for test in controls if len(_RULES - test) == 1}
    if (not positives or any(test != _RULES for test in positives)
            or any(test == _RULES for test in controls)):
        return None
    return required


def _bind_dila(required: set[str], before: dict[str, Any], after: dict[str, Any], lot: str) -> dict[str, Any]:
    # The lookup has already checked all claims, technical identifiers, offsets and lot coverage.
    parent = after["parent"]
    parent_idweb = after["parent_idweb"]
    if after.get("standard_archive") and before["idweb"] in after.get("wrapper_history", ()):
        if parent == before["revision"]:
            parent_idweb = before["idweb"]
        elif isinstance(parent, str) and re.fullmatch(r"[0-9]{6}-[0-9]{4}", parent):
            parent = before["revision"]
            parent_idweb = before["idweb"]
    passed = _checks((before["revision"], before["idweb"]), (parent, parent_idweb),
                     bool(after["claims"]), before["lots"][lot]["wall_deadline"] != after["lots"][lot]["wall_deadline"],
                     before["published"], after["published"])
    if not required <= passed:
        return {}
    return {"original": before["published"], "later": after["published"],
            "original_locator": before["locations"]["published"], "later_locator": after["locations"]["published"]}


def teach_reference(examples: str, examples_sha256: str, *,
                    source_ids: set[str] | None = None) -> dict[str, Any]:
    """Resolve the source binding before opening any target material."""
    pending = {"status": "needs_teaching", "applied": False, "published": False}
    try:
        raw = _read(examples, 128 * 1024)
        _require(hashlib.sha256(raw.encode()).hexdigest() == examples_sha256)
        rows = _samples(raw)
        fits = {name: _fit(rows, name) for name in sorted(rows[0]["later"]["links"])}
    except (ValueError, OSError, TypeError, KeyError, RecursionError, OverflowError):
        return {**pending, "reason": "lesson_unverified"}
    plausible = [name for name, checks in fits.items() if checks is not None]
    if not plausible:
        return {**pending, "reason": "labels_or_binding_inconsistent"}
    if len(plausible) > 1:
        return {**pending, "candidates": plausible, "ask": "distinct_predecessors"}
    field = plausible[0]
    required = fits[field] or set()
    if required != _RULES:
        return {**pending, "ask": "isolated_negatives", "missing": sorted(_RULES - required)}
    count = sum(row["applies"] for row in rows)
    if source_ids is not None:
        for row in rows:
            source_ids.update(_doi(value) for value in (row["original"]["doi"], row["later"]["doi"],
                                                        *row["later"]["links"].values()))
    teaching = {"examples_sha256": examples_sha256, "binding": field, "positive": count, "negative": len(rows) - count}
    return {"method": {"version": "direct-correction-v1", "requires": sorted(required)}, "teaching": teaching}


def transfer_reference(examples: str, examples_sha256: str, index: str, index_sha256: str,
                       original: str, lot: str) -> dict[str, Any]:
    lesson = teach_reference(examples, examples_sha256)
    if "method" not in lesson:
        return lesson
    required = set(lesson["method"]["requires"])
    target = lookup_tenders(index, original=original, lot=lot, index_sha256=index_sha256,
                            review_link=lambda a, b, k: _bind_dila(required, a, b, k))
    return {**lesson, "status": target["status"], "target_binding": "dila-deadline-v1", "target": target}
