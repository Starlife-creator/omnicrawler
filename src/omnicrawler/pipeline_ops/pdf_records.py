"""Opt-in projection of verified workbench outputs, never a PDF parser or writer."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.config import AppConfig
from ..core.errors import PolicyBlockedError
from ..core.models import ExtractedRecord, ProjectedRecordRequest
from ..core.record_storage_identity import ProjectionConflictError
from ..security.egress import redact_url_for_audit
from ..security.paths import require_workspace_path
from ..state import StateStore
from .provenance import pdf_input_dir

MODES = ("none", "pages", "documents", "pages_and_documents")
_MAX_ROWS = 10000                 # per document and source; fail explicitly, never truncate
_MAX_TEXT = 1_000_000
_MAX_CHARS = 8_000_000


class _InvalidDocumentError(ValueError):
    """Only raise with fixed reason codes: reports must not contain document contents."""


def _read_doc(db: sqlite3.Connection, digest: str, mode: str, url: str, fingerprint: str,
              groups: bool) -> tuple[list[ExtractedRecord], Counter[str]]:
    doc = db.execute("SELECT doc_id, page_count,status FROM documents WHERE sha256=?", (digest,)).fetchone()
    if doc is None or doc["doc_id"] != digest or doc["status"] not in ("extracted", "extracted_no_data"):
        raise _InvalidDocumentError("document_not_ready")
    count = doc["page_count"]
    if type(count) is not int or not 1 <= count <= _MAX_ROWS:
        raise _InvalidDocumentError("page_count_invalid_or_over_limit")
    evidence = {"pdf_sha256": digest, "request_fingerprint": fingerprint}
    regions_by_record: dict[str, dict[str, Any]] = {}
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='field_regions'").fetchone():
        for rr in db.execute(
            "SELECT r.record_id AS record_id,g.field_name,g.region_json FROM field_regions g "
            "JOIN records r ON r.record_id=g.record_id WHERE r.doc_id=? ORDER BY r.record_id,g.field_name",
            (digest,),
        ):
            try:
                region = json.loads(rr["region_json"])
            except (TypeError, ValueError):
                raise _InvalidDocumentError("invalid_field_region") from None
            if not isinstance(region, dict):
                raise _InvalidDocumentError("invalid_field_region")
            regions_by_record.setdefault(rr["record_id"], {})[rr["field_name"]] = region
    rows: list[ExtractedRecord] = []
    gaps: Counter[str] = Counter()
    used = 0
    if mode in ("pages", "pages_and_documents"):
        seen = set()
        for page in db.execute(
            "SELECT page_no,substr(final_text,1,?) AS text,parse_method,ocr_status FROM pages "
            "WHERE doc_id=? ORDER BY page_no LIMIT ?", (_MAX_TEXT + 1, digest, _MAX_ROWS + 1),
        ):
            num, text = page["page_no"], page["text"]
            if type(num) is not int or not 1 <= num <= count or num in seen:
                raise _InvalidDocumentError("invalid_page_lineage")
            seen.add(num)
            if not isinstance(text, str) or not text.strip() or page["ocr_status"] == "failed":
                gaps["empty_or_failed_page"] += 1
                continue
            used += len(text)
            if len(text) > _MAX_TEXT or used > _MAX_CHARS:
                raise _InvalidDocumentError("document_size_limit")
            rows.append(ExtractedRecord(url, "pdf_page", {"pdf_sha256": digest, "page_no": num,
                    "text": text, "parse_method": page["parse_method"], "ocr_status": page["ocr_status"]},
                    {**evidence, "page_no": num}))
        if len(seen) != count:
            gaps["missing_page"] += count - len(seen)
    if mode in ("documents", "pages_and_documents"):
        group_cols = "g.group_index, g.first_page, g.last_page" if groups else "NULL,NULL,NULL"
        group_join = " LEFT JOIN record_page_groups g ON g.record_id=r.record_id" if groups else ""
        records = db.execute(
            "SELECT r.record_id,r.record_index,r.review_status,r.validation_status," + group_cols +
            " FROM records r" + group_join + " WHERE r.doc_id=? ORDER BY r.record_index LIMIT ?",
            (digest, _MAX_ROWS + 1),
        )
        written = 0
        for ix, row in enumerate(records):
            rid, idx, review, validation, grp, first, last = row
            if ix >= _MAX_ROWS or type(idx) is not int or not isinstance(rid, str) or not rid:
                raise _InvalidDocumentError("record_count_or_identity_invalid")
            if review == "human_rejected":
                gaps["rejected_record"] += 1
                continue
            detail: dict[str, Any] = {}
            provenance: dict[str, Any] = {}
            value_details: dict[str, Any] = {}
            region_details: dict[str, Any] = {}
            missing = []
            if grp is not None and not (type(grp) is int and type(first) is int and type(last) is int
                                        and 1 <= first <= last <= count):
                raise _InvalidDocumentError("invalid_record_group")
            for n, field in enumerate(db.execute(
                "SELECT * FROM field_values WHERE record_id=? ORDER BY field_name LIMIT 1025", (rid,),
            )):
                row = dict(field)
                name = row.get("field_name")
                raw = row.get("raw_value")
                normalized = row.get("normalized_value")
                val = normalized if normalized not in (None, "") else raw
                page = row.get("page_no")
                if n >= 1024 or not isinstance(name, str) or not name or len(name) > 256:
                    raise _InvalidDocumentError("field_count_or_name_invalid")
                used += len(name)
                if used > _MAX_CHARS:
                    raise _InvalidDocumentError("document_size_limit")
                if val is None or val == "":
                    missing.append(name)
                    continue
                if not isinstance(val, str) or len(val) > _MAX_TEXT:
                    raise _InvalidDocumentError("field_size_invalid")
                if page is not None and (type(page) is not int or not 1 <= page <= count):
                    raise _InvalidDocumentError("invalid_field_page")
                if grp is not None and (page is None or not first <= page <= last):
                    raise _InvalidDocumentError("field_outside_group")
                used += len(val)
                if used > _MAX_CHARS:
                    raise _InvalidDocumentError("document_size_limit")
                detail[name] = val
                provenance[name] = page
                value_details[name] = {
                    "raw": raw, "normalized": normalized, "unit": row.get("unit"),
                    "confidence": row.get("confidence"), "extraction_method": row.get("extraction_method"),
                    "validation_status": row.get("validation_status"),
                }
                region = regions_by_record.get(rid, {}).get(name)
                if region is not None:
                    status = region.get("status")
                    if status == "matched":
                        matches = region.get("matches")
                        if not isinstance(matches, list) or not matches or not isinstance(matches[0], dict):
                            raise _InvalidDocumentError("invalid_field_region")
                        boxes = matches[0].get("boxes")
                        valid_boxes = []
                        if boxes is not None:
                            if not isinstance(boxes, list):
                                raise _InvalidDocumentError("invalid_field_region")
                            for box in boxes:
                                if (not isinstance(box, list) or len(box) != 4 or
                                        any(type(value) not in (int, float) or not math.isfinite(value)
                                            for value in box)):
                                    raise _InvalidDocumentError("invalid_field_region")
                                valid_boxes.append(list(box))
                        region_details[name] = {
                            "status": "matched" if valid_boxes else "unmapped",
                            "page_no": page, "boxes": valid_boxes,
                            "coordinate_system": region.get("coordinate_system"), "dpi": region.get("dpi"),
                        }
                    elif status in ("unmapped", "ambiguous", "invalid_structure"):
                        region_details[name] = {"status": status, "page_no": page}
                    else:
                        raise _InvalidDocumentError("invalid_field_region")
            if not detail:
                gaps["record_without_fields"] += 1
                continue
            data = {"pdf_sha256": digest, "workbench_record_id": rid, "record_index": idx,
                    "fields": detail, "field_pages": provenance, "field_values": value_details,
                    "field_regions": region_details, "missing_fields": missing,
                    "review_status": review, "validation_status": validation}
            if grp is not None:
                data["page_group"] = {"index": grp, "first_page": first, "last_page": last}
            doc_evidence = {**evidence, "workbench_record_id": rid, "field_pages": provenance}
            if review == "needs_review":
                # Propagate an explicit native hold, never turn a source's
                # confidence or auto-acceptance into a host assessment.
                doc_evidence["_quality"] = {
                    "review_required": True, "validation_errors": [], "missing_required": [],
                    "reason": "workbench_needs_review",
                }
            rows.append(ExtractedRecord(url, "pdf_document", data, doc_evidence))
            written += 1
        if not written and not gaps["record_without_fields"] and not gaps["rejected_record"]:
            gaps["no_extracted_fields"] += 1
    return rows, gaps


def _transform_projection(
    record: ExtractedRecord, key: str, transform: Callable[[ExtractedRecord], ExtractedRecord],
) -> ExtractedRecord:
    """Allow business-field transforms, never silently rewrite or restore verified lineage."""
    kind, source = record.record_type, record.source_url
    evidence_names = tuple(record.evidence)
    locator_names: tuple[str, ...] = tuple(name for name in
                          ("pdf_sha256", "page_no", "workbench_record_id", "record_index", "field_pages",
                           "field_values", "field_regions", "page_group")
                          if name in record.data)
    if kind == "pdf_document":
        # The status belongs to the verified workbench snapshot. A
        # transformer must not change the hold or add an assessment.
        locator_names = (*locator_names, "review_status")
        if "_quality" not in evidence_names:
            evidence_names = (*evidence_names, "_quality")

    def lineage(value: ExtractedRecord) -> str:
        # Immutable even when nested maps are changed in place; typed JSON
        # also keeps True distinct from a page number of 1.
        return json.dumps([{name: value.evidence[name] for name in evidence_names if name in value.evidence},
                           {name: value.data[name] for name in locator_names if name in value.data}], sort_keys=True)

    expected = lineage(record)
    # Snapshot callback-owned content before checking lineage and queuing it.
    value = deepcopy(transform(record))
    if value.record_type != kind or value.source_url != source or lineage(value) != expected:
        raise _InvalidDocumentError("projection_lineage_changed")
    value.data["pdf_record_key"] = key
    return value


def projection_issue_message(report: dict[str, Any]) -> str:
    """Explain missing fields without exposing record values or misdiagnosing other failures."""
    prefix = f"PDF 主记录有 {report['incomplete_sources']} 份来源未完整交付。"
    issues = set(report["issues"])
    if (report["mode"] in ("documents", "pages_and_documents")
            and issues and issues <= {"no_extracted_fields", "record_without_fields"}):
        return (prefix + "有文档未提取到可交付的非空业务字段；请在文档工作台核对字段和提取规则。"
                "如果只需要逐页正文，可将 processors.pdf.main_records 设为 pages；"
                "重跑同一文件时，可用单独的空白任务工作区重新处理，保留原工作区。")
    return prefix + "请查看 PDF 检查点及工作台复核。"


def promote_pdf_records(config: AppConfig, state: StateStore, run_id: str, summary: dict[str, Any],
                        transform: Callable[[ExtractedRecord], ExtractedRecord],
                        accept: Callable[[ProjectedRecordRequest, list[ExtractedRecord]], int]) -> dict[str, Any]:
    """Use only artifacts from this run. This never imports an old output CSV or rewrites the workbench."""
    from ..services.document_facade import document_project, load_pdf_config

    mode = config.section("processors")["pdf"]["main_records"]
    if mode not in MODES[1:]:
        raise ValueError("PDF 主记录模式无效")
    receipts = state.rows(
        "SELECT DISTINCT sha256,source_url,request_fingerprint,local_path FROM run_artifacts WHERE run_id=? "
        "AND lower(local_path) LIKE '%.pdf' ORDER BY sha256,source_url,request_fingerprint,local_path", (run_id,))
    report: dict[str, Any] = {"mode": mode, "sources": len(receipts), "records": 0, "incomplete_sources": 0,
                              "issues": {}, "status": "no_current_pdf" if not receipts else "complete"}
    if not receipts:
        return report
    blocked = summary.get("main_record_preflight")
    if blocked in {"independent_project_input", "independent_project_outputs"}:
        return {**report, "incomplete_sources": len(receipts), "status": "failed", "issues": {blocked: len(receipts)}}
    result = summary.get("result")
    if (not isinstance(result, dict) or result.get("stopped")
            or not isinstance(result.get("processing"), dict) or result["processing"].get("stopped")
            or not isinstance(result.get("extract"), dict) or result["extract"].get("failed") is True
            or not isinstance(result.get("export"), dict) or result["export"].get("failed")):
        reason = "missing_verified_source" if not summary.get("documents", 0) else "stage_incomplete"
        return {**report, "incomplete_sources": len(receipts), "status": "failed", "issues": {reason: len(receipts)}}
    with document_project(config):
        project = load_pdf_config(summary["project_config"])
    if Path(project.input_dir).resolve() != pdf_input_dir(config).resolve():
        return {**report, "incomplete_sources": len(receipts), "status": "failed", "issues": {"independent_project_input": len(receipts)}}
    settings = config.section("processors")["pdf"]
    confirmed = settings.get("require_confirmed_generation") is True
    if confirmed:
        from ..services.confirmed_pdf_generation import (
            ConfirmedPDFGenerationError,
            open_confirmed_pdf_generation,
        )

        unavailable = "confirmed_generation_unavailable"
        failed = {**report, "incomplete_sources": len(receipts), "status": "failed",
                  "issues": {unavailable: len(receipts)}}
        if (result.get("failed") or result["processing"].get("failed")
                or result.get("cancelled") or result["processing"].get("cancelled")
                or result["extract"].get("cancelled") or result["export"].get("cancelled")
                or result.get("input_selection") != "current_verified_batch"):
            return failed
        path = config.resolve(configured) if (configured := str(settings.get("project_config", "")).strip()) else (
            config.workspace / "pdf" / "project.yaml"
        )
        generation = result.get("confirmed_generation")
        if not isinstance(generation, str) or Path(summary["project_config"]).resolve() != path.resolve():
            return failed
        try:
            expected_sources = {
                (str(require_workspace_path(r["local_path"], root=config.workspace, what="PDF 文件")),
                 r["sha256"], r["source_url"]) for r in receipts
            }
            connection = open_confirmed_pdf_generation(
                workspace=config.workspace, work_dir=Path(project.work_dir), project_config=path,
                expected_generation=generation, expected_host_run_id=run_id,
                expected_sources=expected_sources,
            )
        except (ConfirmedPDFGenerationError, ValueError, OSError):
            return failed
    else:
        path = require_workspace_path(project.database, root=config.workspace, what="PDF 主记录数据库")
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    issues: Counter[str] = Counter()
    seen = set()
    with closing(connection) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        groups = bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='record_page_groups'").fetchone())
        for receipt in receipts:
            digest, raw, fp = receipt["sha256"], receipt["source_url"], receipt["request_fingerprint"]
            if (digest, raw, fp) in seen:
                continue
            seen.add((digest, raw, fp))
            try:
                file = require_workspace_path(receipt["local_path"], root=config.workspace, what="PDF 文件")
                if not file.is_relative_to(pdf_input_dir(config)) or not file.is_file():
                    raise _InvalidDocumentError("missing_verified_source")
                with file.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                        raise _InvalidDocumentError("source_changed")
                # Keep local paths/credential-bearing query parameters out of ordinary deliveries.
                url = (urlsplit(redact_url_for_audit(raw))._replace(query="", fragment="").geturl()
                       if urlsplit(raw).scheme in {"http", "https"} else "urn:omnicrawler:pdf:" + digest)
                records, gaps = _read_doc(db, digest, mode, url, fp, groups)
            except OSError:
                issues["source_unreadable"] += 1
                report["incomplete_sources"] += 1
                continue
            except _InvalidDocumentError as exc:
                issues[str(exc)] += 1
                report["incomplete_sources"] += 1
                continue
            # Only this validated receipt can name the source and its slots.
            # Build the whole source batch before a transformer or retry can
            # publish a subset. Never log source contents or plugin exceptions.
            source_key = hashlib.sha256(json.dumps([fp, raw, digest]).encode()).hexdigest()
            projected = []
            keys = []
            try:
                for record in records:
                    kind = record.record_type
                    slot = record.data["page_no"] if kind == "pdf_page" else record.data["workbench_record_id"]
                    key = hashlib.sha256(f"{fp}:{raw}:{digest}:{kind}:{slot}".encode()).hexdigest()
                    projected.append(_transform_projection(record, key, transform))
                    keys.append(key)
            except PolicyBlockedError:
                raise
            except _InvalidDocumentError as exc:
                gaps[str(exc)] += 1
            except Exception:  # Transformer failed for this source, not for unrelated input.
                gaps["projection_transform_failed"] += 1
            else:
                request = ProjectedRecordRequest(url, _fingerprint_pin=fp, source_key=source_key, record_keys=tuple(keys))
                try:
                    accept(request, projected)
                except ProjectionConflictError:
                    gaps["projection_identity_conflict"] += 1
                else:
                    # Count delivered rows, not INSERTs: identical retries
                    # reference the same accepted rows, without adding more.
                    report["records"] += len(projected)
            if gaps:
                report["incomplete_sources"] += 1
                issues.update(gaps)
    report["sources"] = len(seen)
    report["issues"] = dict(issues)
    if report["incomplete_sources"]:
        report["status"] = "partial" if report["records"] else "failed"
    return report
