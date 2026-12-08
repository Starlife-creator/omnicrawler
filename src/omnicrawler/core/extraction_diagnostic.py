"""Privacy-safe vocabulary for an inconclusive extraction (never evidence of deletion)."""
from __future__ import annotations

from typing import Any

NO_MATCH_REASONS = frozenset({
    "empty_response", "no_candidate_blocks", "all_candidates_noise",
    "below_density_threshold", "unspecified_empty",
})
_COUNTS = ("candidate_blocks", "accepted_blocks")


def empty_extraction_diagnostic(value: Any) -> dict[str, str | int]:
    """Validate an opt-in plugin receipt without copying free text or arbitrary fields."""
    if not isinstance(value, dict) or set(value) - {"reason", *_COUNTS}:
        raise ValueError("invalid extraction_diagnostic fields")
    reason = value.get("reason")
    if not isinstance(reason, str) or reason not in NO_MATCH_REASONS:
        raise ValueError("unsupported extraction_diagnostic reason")
    result: dict[str, str | int] = {"reason": reason}
    for key in _COUNTS:
        if key in value:
            count = value[key]
            if type(count) is not int or not 0 <= count <= 2_147_483_647:
                raise ValueError("invalid extraction_diagnostic block count")
            result[key] = count
    if result.get("accepted_blocks", 0) != 0:
        raise ValueError("empty extraction cannot have accepted blocks")
    return result
