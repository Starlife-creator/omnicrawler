"""Value selection for an explicitly formatted field display descriptor."""

from __future__ import annotations

from typing import Any


def descriptor_display_value(descriptor: dict[str, Any]) -> Any:
    """Keep an explicitly normalized value, including null and other falsey values."""
    return descriptor.get("normalized_value", descriptor.get("value", ""))
