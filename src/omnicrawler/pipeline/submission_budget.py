"""Bounded coordinator submission counts, separate from pages and network traffic."""
from __future__ import annotations

from typing import Any

from ..core.models import CrawlRequest

_ROLES = frozenset({"seed", "pagination", "asset", "page", "other"})


def submission_role(request: CrawlRequest) -> str:
    """One primary role per submitted future; never infer page value or grant access."""
    if request.kind == "asset":
        return "asset"
    if request.depth == 0:
        return "seed"
    # SQLite's json_set stores a late Next annotation as integer 1, not JSON true.
    if request.meta.get("_priority_next") == 1 or request.meta.get("_api_pagination_generated") == 1:
        return "pagination"
    return "page" if request.kind == "page" else "other"


def submission_receipt(raw: object, processed: object, pending: int) -> dict[str, Any] | None:
    """Validate a run's own checkpoint. Hitting the limit alone does not imply truncation."""
    if not isinstance(raw, dict) or type(processed) is not int:
        return None
    total, maximum = raw.get("submitted"), raw.get("maximum")
    roles, interrupted = raw.get("by_role"), raw.get("interrupted")
    if (type(total) is not int or type(maximum) is not int or type(interrupted) is not bool
            or maximum <= 0 or not 0 <= processed <= total <= maximum
            or not isinstance(roles, dict) or len(roles) > len(_ROLES)
            or any(k not in _ROLES or type(n) is not int or n < 0 for k, n in roles.items())
            or sum(roles.values()) != total):
        return None
    return {"maximum": maximum, "submitted": total, "by_role": dict(roles), "interrupted": interrupted,
            "truncated": pending > 0 and total == maximum and not interrupted}
