"""An extra exporter may be explicitly optional; the primary never is."""
from __future__ import annotations

from typing import Any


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
