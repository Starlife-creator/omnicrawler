"""Policy for the built-in delivery and required or optional supplemental exporters."""
from __future__ import annotations

from typing import Any


def configured_exporters(outputs: dict[str, Any]) -> list[str]:
    """Resolve actual names in invocation order; the first entry is the primary."""
    primary = str(outputs.get("exporter", "default")).strip().casefold() or "default"
    extras_raw = outputs.get("plugin_exporters", [])
    if not isinstance(extras_raw, list):
        raise TypeError("outputs.plugin_exporters must be a list")
    names = [primary, *(str(item).strip().casefold() for item in extras_raw)]
    return list(dict.fromkeys(name for name in names if name))


def _readback(outputs: dict[str, Any], option: str, product: str | None) -> bool:
    enabled = outputs.get(option, False)
    if not isinstance(enabled, bool):
        raise ValueError(f"outputs.{option} 必须为布尔值")
    if enabled:
        primary = str(outputs.get("exporter", "default")).strip().casefold() or "default"
        if primary != "default" or (product is not None and outputs.get(product, True) is not True):
            requirement = f" 且 outputs.{product} 为 true" if product is not None else ""
            raise ValueError(f"outputs.{option} 需要内置主导出器 default{requirement}")
    return enabled


def verify_jsonl_requested(outputs: dict[str, Any]) -> bool:
    return _readback(outputs, "verify_jsonl", "jsonl")


def verify_records_csv_requested(outputs: dict[str, Any]) -> bool:
    return _readback(outputs, "verify_records_csv", "csv")


def verify_records_xlsx_requested(outputs: dict[str, Any]) -> bool:
    return _readback(outputs, "verify_records_xlsx", "xlsx")


def verify_records_parquet_requested(outputs: dict[str, Any]) -> bool:
    enabled = _readback(outputs, "verify_records_parquet", "parquet")
    if enabled and outputs.get("parquet", False) is not True:
        raise ValueError("outputs.verify_records_parquet 需要 outputs.parquet=true")
    return enabled


def retain_verified_previous_requested(outputs: dict[str, Any]) -> bool:
    enabled = _readback(outputs, "retain_verified_previous", None)
    if enabled and (configured_exporters(outputs) != ["default"]
                    or not any(outputs.get(fmt, True) is True for fmt in ("jsonl", "csv"))):
        raise ValueError("outputs.retain_verified_previous 需要单一内置导出器及 CSV 或 JSONL")
    return enabled


def verify_artifact_report_requested(outputs: dict[str, Any]) -> bool:
    # The built-in report is unconditional, even without table exports.
    return _readback(outputs, "verify_artifact_report", None)


def optional_exporters(outputs: dict[str, Any]) -> set[str]:
    raw = outputs.get("optional_plugin_exporters", [])
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item.strip() for item in raw):
        raise ValueError("outputs.optional_plugin_exporters 必须是附加导出器 ID 数组")
    names = {item.strip().casefold() for item in raw}
    primary = str(outputs.get("exporter", "default")).strip().casefold() or "default"
    extra = outputs.get("plugin_exporters", [])
    configured = {str(item).strip().casefold() for item in extra} if isinstance(extra, list) else set()
    if primary in names or not names <= configured:
        raise ValueError("outputs.optional_plugin_exporters 只能引用已配置的附加导出器，不能包含主导出器")
    return names


def failed_exporter_names(result: object) -> list[str]:
    """Only accept the host's structured outcome; old/custom results may have any shape."""
    if not isinstance(result, dict):
        return []
    outcome = result.get("delivery_outcome")
    attempts = outcome.get("exporters") if isinstance(outcome, dict) else None
    if not isinstance(attempts, dict):
        return []
    return [name for name, entry in attempts.items() if isinstance(name, str)
            and isinstance(entry, dict) and entry.get("status") == "failed"]
