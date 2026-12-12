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


def pdf_outcome(result: Any) -> str:
    """A legacy 'stopped' flag accompanies both failures and user cancellation."""
    if not isinstance(result, dict):
        return "succeeded"
    status = result.get("status")
    if result.get("cancelled") or status == "cancelled":
        return "cancelled"
    if result.get("ok") is False or result.get("failed") or status == "failed":
        return "failed"
    nested = [pdf_outcome(result[key]) for key in _STAGES if isinstance(result.get(key), dict)]
    if "failed" in nested:
        return "failed"
    if "cancelled" in nested:
        return "cancelled"
    if (result.get("auto_unavailable") or result.get("invalid") or result.get("encrypted")
            or result.get("incomplete") or result.get("published") is False
            or status in ("partial_success", "partial") or "partial_success" in nested):
        return "partial_success"
    if result.get("stopped"):
        return "cancelled"
    return "succeeded"
