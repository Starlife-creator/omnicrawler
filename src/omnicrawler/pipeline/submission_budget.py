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

def validate_role_reserves(raw: object, maximum: int) -> dict[str, int]:
    """Validate optional reserved role slots against the global submission cap."""
    if raw is None or raw == {}:
        return {}
    if not isinstance(raw, dict) or len(raw) > len(_ROLES):
        raise ValueError("crawl.role_request_reserves 须为角色到非负整数的映射")
    reserves: dict[str, int] = {}
    for key, value in raw.items():
        if key not in _ROLES or type(value) is not int or value < 0:
            raise ValueError("crawl.role_request_reserves 含未知角色或非非负整数:" + str(key))
        if value:
            reserves[key] = value
    if sum(reserves.values()) > maximum:
        raise ValueError("crawl.role_request_reserves 的保留总数不能超过 crawl.max_requests")
    return reserves


def allowed_submission_roles(
    reserves: dict[str, int], used: dict[str, int], pending: dict[str, int], maximum: int,
) -> frozenset[str]:
    """Roles admitted for one slot; empty-role reserves are borrowable.

    Each role may use its own remaining reserve regardless of other demand.  A
    role without remaining reserve may borrow only capacity that is neither
    unsubmitted absolute capacity nor still needed by another role's pending
    work.  Reserving only up to the role's remaining pending count releases an
    empty bucket immediately to other roles.
    """
    total = sum(used.values())
    outstanding = 0
    for role, quota in reserves.items():
        remaining = max(0, quota - used.get(role, 0))
        outstanding += min(remaining, max(0, pending.get(role, 0)))
    borrowable = maximum - total - outstanding
    allowed = []
    for role in _ROLES:
        remaining = max(0, reserves.get(role, 0) - used.get(role, 0))
        if remaining > 0 or borrowable > 0:
            allowed.append(role)
    return frozenset(allowed)
