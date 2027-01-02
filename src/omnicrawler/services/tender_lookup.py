"""Find direct DILA deadline references in one explicitly approved offline snapshot."""
from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.archived_source import read_archived_source
from ..core.models import CrawlRequest
from ..extraction.dila_eforms import parse_dila_notice
from .coverage_inputs import _read as _read_literal
from .delivery_views import load_unique_json
from .tender_review import _consistent_internal_ids, _issues

_WEB = r"[0-9]{2}-[0-9]{1,8}"
_SOURCE = re.compile(
    r"https://echanges\.dila\.gouv\.fr/OPENDATA/BOAMP/(?:FluxHistorique/Boamp_v240/)?"
    r"[0-9]{4}/[0-9]{2}/[0-9]{2}/" + _WEB + r"\.xml"
)
_FIELDS = {"url", "final_url", "request_fingerprint", "status_code", "content_type", "size_bytes", "content_sha256"}
_LIMIT = 2 * 1024 * 1024
_INVALID = "须提供已核准的本地回执索引、准确摘要、原公告 IDWEB 和技术标段编号"


def _validate(row: Any) -> int:
    if not isinstance(row, dict) or set(row) != _FIELDS:
        raise ValueError
    url, size, digest = row["url"], row["size_bytes"], row["content_sha256"]
    if (not isinstance(url, str) or not _SOURCE.fullmatch(url) or row["final_url"] != url
            or row["request_fingerprint"] != CrawlRequest(url).fingerprint
            or type(row["status_code"]) is not int or row["status_code"] != 200
            or row["content_type"] not in ("application/xml", "text/xml")
            or type(size) is not int or not 0 < size <= _LIMIT
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
        raise ValueError
    return size


def _snapshot(index: str, digest: str) -> dict[str, Any]:
    # Pin the exact approved bytes, including line endings, before accessing any object.
    data = _read_literal(index, 128 * 1024).encode("utf-8")
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError
    doc = load_unique_json(data)
    if (not isinstance(doc, dict) or set(doc) != {"version", "complete", "receipts"}
            or type(doc["version"]) is not int or doc["version"] != 1 or type(doc["complete"]) is not bool
            or not isinstance(doc["receipts"], list) or not 1 <= len(doc["receipts"]) <= 32
            or sum(_validate(r) for r in doc["receipts"]) > 16 * 1024 * 1024):
        raise ValueError
    return doc


def _notice(workspace: Path, row: dict[str, Any], slot: int) -> dict[str, Any]:
    # There is no path field in the projection. No directory walk, URL resolution or task loading.
    # Mirror Pipeline._handle_result on this host; do not probe alternate extensions.
    # Some MIME tables map application/xml to .xsl. Treat bytes only as DILA XML, never as a stylesheet.
    mime = row["content_type"]
    suffix = mimetypes.guess_extension(mime)
    if suffix != ".xml" and not (mime == "application/xml" and suffix == ".xsl"):
        raise ValueError
    root = workspace / "raw"
    path = root / f"{row['request_fingerprint']}_{row['content_sha256'][:12]}{suffix}"
    directory = root.lstat()
    if not stat.S_ISDIR(directory.st_mode) or getattr(directory, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError
    meta = path.lstat()
    if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1
            or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise ValueError
    response, opened = read_archived_source(
        root, workspace, {**row, "raw_path": str(path)}, row["size_bytes"], label="XML", suffixes={suffix},
    )
    if not os.path.samestat(meta, opened) or opened.st_nlink != 1:
        raise ValueError
    doc = parse_dila_notice(response.body, "time.reception-des-offres", row["url"])
    if "technical_context" in doc and not _consistent_internal_ids([doc]):
        raise ValueError
    doc.update(slot=slot, sha256=row["content_sha256"])
    return doc


def _reference(doc: dict[str, Any], lot: str) -> dict[str, Any]:
    return {"slot": doc["slot"], "sha256": doc["sha256"], "lot_locator": doc["lots"][lot]["lot_locator"],
            "deadline_locator": doc["lots"][lot]["locator"]}


def lookup_tenders(index: str, *, original: str, lot: str, index_sha256: str,
                   review_link: Callable[[dict[str, Any], dict[str, Any], str], dict[str, Any]] | None = None,
                   ) -> dict[str, Any]:
    """Return review candidates only. A frozen index cannot establish a publisher watermark."""
    try:
        if (not re.fullmatch(_WEB, original) or not re.fullmatch("LOT-[0-9]{4}", lot)
                or not re.fullmatch("[0-9a-f]{64}", index_sha256)):
            raise ValueError
        snapshot = _snapshot(index, index_sha256)
    except (OSError, ValueError, RecursionError, OverflowError):
        raise ValueError(_INVALID) from None
    workspace = Path(index).absolute().parent
    report: dict[str, Any] = {
        "status": "incomplete", "scope": "declared_archive_only", "source_watermark": None,
        "index_sha256": index_sha256, "index_declared_complete": snapshot["complete"],
        "source_identity_authenticated": False, "run_identity_authenticated": False,
        "applied": False, "published": False, "lot": lot,
        "candidates": [], "duplicates": 0, "verified_receipts": 0,
    }
    by_web: dict[str, dict[str, Any]] = {}
    revisions: set[str] = set()
    for slot, row in enumerate(snapshot["receipts"], 1):
        try:
            doc = _notice(workspace, row, slot)
        except (OSError, ValueError, OverflowError, RecursionError):
            return {**report, "reason": "material_unverified", "slot": slot}
        report["verified_receipts"] += 1
        if doc["idweb"] in by_web and by_web[doc["idweb"]]["sha256"] == doc["sha256"]:
            report["duplicates"] += 1
            continue
        if doc["idweb"] in by_web or doc["revision"] in revisions:
            return {**report, "reason": "ambiguous_identity", "slot": slot}
        by_web[doc["idweb"]] = doc
        revisions.add(doc["revision"])

    before = by_web.get(original)
    if not before or "parent" in before or lot not in before["lots"]:
        return {**report, "reason": "original_or_lot_unverified"}
    report["original"] = _reference(before, lot)
    if not snapshot["complete"]:
        return {**report, "reason": "index_interrupted"}

    # One direct successor only. Never infer a latest version from the order of the rows.
    matches = [doc for doc in by_web.values() if doc.get("parent") == before["revision"]
               or doc.get("parent_idweb") == original
               or (doc.get("standard_archive") and original in doc.get("wrapper_history", ()))]
    if len(matches) > 1:
        return {**report, "reason": "ambiguous_successor"}
    if matches:
        after = matches[0]
        # Check all supplied identifiers in both directions, including lots other than the requested one.
        if (_issues(before, after)
                or ("technical_context" in before and not _consistent_internal_ids([before, after]))
                or any(old["offset"] != after["lots"][key]["offset"] for key, old in before["lots"].items())):
            return {**report, "reason": "conflicting_link", "slot": after["slot"]}
        changed_lots = {key for key in before["lots"]
                        if before["lots"][key]["wall_deadline"] != after["lots"][key]["wall_deadline"]}
        if changed_lots and not after["claims"]:
            return {**report, "reason": "conflicting_link", "slot": after["slot"]}
        if before["lots"][lot]["wall_deadline"] != after["lots"][lot]["wall_deadline"]:
            if review_link is not None:
                evidence = review_link(before, after, lot)
                if not evidence:
                    return {**report, "reason": "relation_unverified", "slot": after["slot"]}
                report["time_evidence"] = evidence
            seed = f"dila-direct-v1:{before['sha256']}:{after['sha256']}:{lot}"
            report["candidates"].append({
                **_reference(after, lot), "candidate_id": hashlib.sha256(seed.encode()).hexdigest(),
                "parent_locator": after["locations"]["parent"], "idweb_locator": after["locations"]["parent_idweb"],
            })
    report["status"] = "candidates_for_review" if report["candidates"] else "no_match_in_index"
    return report
