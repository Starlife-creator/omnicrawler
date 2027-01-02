"""Value selection for an explicitly formatted field display descriptor."""

from __future__ import annotations

from math import isfinite
from typing import Any, Literal


def descriptor_display_value(descriptor: dict[str, Any]) -> Any:
    """Keep an explicitly normalized value, including null and other falsey values."""
    if "normalized_value" in descriptor:
        return descriptor["normalized_value"]
    if "normalized" in descriptor:
        return descriptor["normalized"]
    return descriptor.get("value", "")


def scalar_tooltip_kind(value: Any) -> Literal["null", "boolean", "integer", "number", "empty-text"] | None:
    """Classify the displayed scalar without returning its text or inferring evidence."""
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer"
    if type(value) is float and isfinite(value):
        return "number"
    if type(value) is str and value == "":
        return "empty-text"
    return None
