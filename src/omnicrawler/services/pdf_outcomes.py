"""Decode the PDF workbench's nested stage results at the host boundary."""
from __future__ import annotations

from typing import Any

_STAGES = ("result", "processing", "ingest", "parse", "ocr", "text_export", "extract", "export")


def checked_reply(reply: Any) -> Any:
    """Typed entry points must never accept a plugin error in place of real data."""
    if isinstance(reply, dict) and reply.get("ok") is False:
        detail = reply.get("error")
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("code")
        raise ValueError(str(detail or "文档工作台拒绝执行，请检查项目配置与工作台版本"))
    return reply


def _legacy_historical_export(result: dict[str, Any]) -> bool:
    """Recognize only a full legacy run that exported old rows without current inputs."""
    if result.get("input_selection") not in (None, "legacy_directory_scan"):
        return False
    processing, extract, export = (result.get(key) for key in ("processing", "extract", "export"))
    if not isinstance(processing, dict) or not isinstance(extract, dict) or not isinstance(export, dict):
        return False
    ingest = processing.get("ingest")
    if not isinstance(ingest, dict):
        return False
    found, selected, records = ingest.get("found"), extract.get("selected"), export.get("records")
    return (type(found) is int and found == 0 and type(selected) is int and selected == 0
            and type(records) is int and records > 0)


def pdf_outcome_detail(result: Any) -> tuple[str, str | None]:
    """Return the host outcome and an optional reason for a misleading legacy export."""
    if not isinstance(result, dict):
        return "succeeded", None
    status = result.get("status")
    if result.get("cancelled") or status == "cancelled":
        return "cancelled", None
    if result.get("ok") is False or result.get("failed") or status == "failed":
        return "failed", None
    nested = [pdf_outcome_detail(result[key]) for key in _STAGES if isinstance(result.get(key), dict)]
    if any(item == "failed" for item, _ in nested):
        return "failed", None
    if any(item == "cancelled" for item, _ in nested):
        return "cancelled", None
    if (result.get("auto_unavailable") or result.get("invalid") or result.get("encrypted")
            or result.get("incomplete") or result.get("published") is False
            or status in ("partial_success", "partial") or ("partial_success", None) in nested):
        return "partial_success", None
    # A new historical-only diagnosis must never obscure an actual stop.
    if result.get("stopped"):
        return "cancelled", None
    if _legacy_historical_export(result) or ("partial_success", "no_current_pdf_input") in nested:
        return "partial_success", "no_current_pdf_input"
    return "succeeded", None


def pdf_outcome(result: Any) -> str:
    """Keep the existing status vocabulary, including partial success for old-only output."""
    return pdf_outcome_detail(result)[0]
