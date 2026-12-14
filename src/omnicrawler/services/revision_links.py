"""Compare a declared two-document correction and its cited original. Never apply it."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from .delivery_views import load_unique_json
from .document_facade import preview_revisions
from .revision_materials import _require_local, _verify_materials

_SMALL = 2 * 1024 * 1024
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_PLACEHOLDER = {"unknown", "none", "null", "tbd", "all", "unspecified", "na", "n/a", "-", "unavailable"}


def _token(value: Any) -> bool:
    return (isinstance(value, str) and _TOKEN.fullmatch(value) is not None
            and value.lower() not in _PLACEHOLDER)


def _key(parts: list[str]) -> bool:
    if len(parts) != 4 or not re.fullmatch(r"[1-9][0-9]{3}", parts[1]):
        return False
    authority = parts[0].split(":")
    return len(authority) == 2 and all(_token(p) for p in (*authority, parts[2], parts[3]))


def _read(path: Path, limit: int) -> bytes:
    _require_local(path)
    if not path.is_file():
        raise ValueError("需要本地文件")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("文件过大")
    return raw


def _matches(material: Any, revision: dict[str, Any], kind: str) -> bool:
    """Match all positions and text values to the same bytes used for the digest."""
    if (not isinstance(material, dict)
            or set(material) != {"source", "document", "version", "kind", "predecessor", "rows"}
            or material["kind"] != kind or material["source"] != revision["evidence"]["source"]
            or not all(_token(material[k]) for k in ("source", "document", "version"))
            or not re.fullmatch(r"[a-z][a-z0-9]*(?:[-._][a-z0-9]+)*", material["source"])):
        return False
    rows = material["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) == len(revision["writes"]) <= 128:
        return False
    for i, (row, patch) in enumerate(zip(rows, revision["writes"], strict=True)):
        if (not isinstance(row, dict) or set(row) != {"key", "parent_row", "values"}
                or row["key"] != patch["key"] or not _key(patch["key"])
                or row["values"] != patch["values"] or (kind == "original" and row["parent_row"] is not None)):
            return False
        for field, value in patch["values"].items():
            if (not _token(field) or not isinstance(value, str) or not value.strip()
                    or value.strip().lower() in _PLACEHOLDER
                    or patch["locators"][field] != f"/rows/{i}/values/{field}"):
                return False
    return True


def _reason(report: dict[str, Any], reason: str) -> dict[str, Any]:
    return {**report, "unresolved": [{"reason": reason}]}


def _compare(report: dict[str, Any], before: dict[str, Any], after: dict[str, Any],
             selection: dict[str, Any]) -> dict[str, Any]:
    if (before["predecessor"] is not None
            or after["predecessor"] != [before[k] for k in ("source", "document", "version")]):
        return _reason(report, "predecessor_mismatch")
    if (before["source"] == after["source"]
            or all(before[k].lower() == after[k].lower() for k in ("document", "version"))):
        return _reason(report, "distinct_origin_unproven")
    scope = selection.get("keys", [r["key"] for r in after["rows"]])
    selected = {tuple(k) for k in scope}
    if ("fields" in selection or len(selected) != len(scope)
            or not selected <= {tuple(r["key"]) for r in after["rows"]}):
        return _reason(report, "unsupported_selection")
    links, unresolved = report["links"], report["unresolved"]
    for child, row in enumerate(after["rows"], 1):
        parent = row["parent_row"]
        if type(parent) is not int or not 1 <= parent <= len(before["rows"]):
            unresolved.append({"child_row": child, "reason": "parent_row_unknown"})
            continue
        anchor = before["rows"][parent - 1]
        if row["key"] != anchor["key"]:
            unresolved.append({"child_row": child, "reason": "scope_mismatch"})
            continue
        fields = row["values"]
        original = anchor["values"]
        if not fields.keys() <= original.keys() or fields.items() <= original.items():
            unresolved.append({"child_row": child, "reason": "no_comparable_change"})
            continue
        if tuple(row["key"]) not in selected:
            report["excluded"].append({"child_row": child, "parent_row": parent})
            continue
        links.append({"child_row": child, "parent_row": parent,
                      "changed_fields": sum(original[k] != value for k, value in fields.items())})
    if links:
        report["status"] = "partial" if unresolved else "candidates_for_review"
    elif not unresolved:
        report["status"] = "no_selected_links"
    return report


def review_revision_links(fixture: Path, manifest: Path | None) -> dict[str, Any]:
    """Only local receipts; the namespaces and citation semantics remain input claims."""
    report: dict[str, Any] = {
        "mode": "revision_link_review", "status": "unresolved", "links": [], "unresolved": [],
        "evidence": [], "excluded": [], "source_identity_authenticated": False, "applied": False, "published": False,
    }
    if manifest is None:
        return _reason(report, "one_manifest_required")
    try:
        raw = _read(fixture, _SMALL)
        report["input_sha256"] = hashlib.sha256(raw).hexdigest()
        bundle = load_unique_json(raw)
        projection = preview_revisions(bundle)
        order = projection["applied_to_preview"]
        if projection["status"] != "ready_for_review" or len(order) != 2:
            return _reason(report, "direct_pair_required")
        revisions: dict[str, dict[str, Any]] = {}
        for item in bundle["revisions"]:
            # The projection compares fields by key; link pointers also require exact row order.
            if revisions.setdefault(item["revision"], item) != item:
                return _reason(report, "ambiguous_row_order")
        files = load_unique_json(_read(manifest, 128 * 1024))
        receipt, snapshots = _verify_materials(bundle, files, manifest.parent.resolve(), capture_limit=_SMALL)
        if receipt["issues"]:
            return _reason(report, "materials_unverified")
        parent, child = order
        before, after = (load_unique_json(snapshots[key]) for key in order)
        if not (_matches(before, revisions[parent], "original") and _matches(after, revisions[child], "correction")):
            return _reason(report, "unsupported_or_mismatched_receipt")
        report["evidence"] = [{"sha256": revisions[key]["evidence"]["sha256"],
                               "rows": len(revisions[key]["writes"])} for key in order]
        return _compare(report, before, after, bundle.get("selection", {}))
    except (ValueError, OSError, RuntimeError):
        # Do not repeat a duplicate JSON key, a material path or source data in errors.
        return _reason(report, "invalid_or_unreadable_input")
