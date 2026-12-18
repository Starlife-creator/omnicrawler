"""Admit explicit companion values for display, not as extraction evidence."""

from __future__ import annotations

from typing import Any

from ..core.field_display import descriptor_display_value
from .field_trace import FieldTrace, _same, inspect_field


def inspect_display_field(record: dict[str, Any], name: str, value: Any) -> FieldTrace:
    """Keep the canonical trace; a companion-only value can have row-level display."""
    trace = inspect_field(record, name, value)
    if trace.level != "missing":
        return trace
    companions = record.get("field_values")
    descriptor = companions.get(name) if isinstance(companions, dict) else None
    if (not isinstance(descriptor, dict) or "normalized_value" not in descriptor
            or not _same(value, descriptor_display_value(descriptor))):
        return trace
    evidence = record.get("evidence")
    quality = evidence.get("_quality") if isinstance(evidence, dict) else None
    quality = quality if isinstance(quality, dict) else {}
    # Match the review model's precedence, including an explicitly empty list.
    required = quality.get("missing_required", record.get("missing_required", ()))
    if any(isinstance(names, (list, tuple)) and name in names
           for names in (quality.get("missing_fields"), required)):
        return trace
    # A field-specific assessment still belongs to the canonical review,
    # even if its data is absent. Do not replace it with display evidence.
    checks = quality.get("field_checks")
    if isinstance(checks, dict) and name in checks:
        return trace
    # Do not copy raw values, locators, or confidence from a companion.
    return FieldTrace("row")
