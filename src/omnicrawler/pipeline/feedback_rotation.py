"""Optional one-claim pauses in the existing earned, exact-priority tie break."""
from __future__ import annotations

from ..core.models import CrawlRequest


class FeedbackRotation:
    """Run-local admission bookkeeping, never a reward estimate or a queue."""

    def __init__(self, maximum: int):
        self.maximum = maximum
        self._streak = self._peer_batches = self._ordinary_turns = 0
        self._eligible: set[tuple[str, str]] = set()

    def offer(self, eligible: list[tuple[str, str]]) -> list[tuple[str, str]]:
        # Called only for ordinary windows inside claim. If there are multiple
        # windows, do not retain a nomination after a more recent refusal.
        self._eligible = set(eligible)
        return [] if self._streak >= self.maximum else eligible

    def observe(self, batch: list[CrawlRequest]) -> None:
        eligible, self._eligible = self._eligible, set()
        if not batch:
            return  # An occupied domain is not an ordinary turn.
        if eligible and self._streak >= self.maximum:
            self._ordinary_turns += 1
        elif eligible and any(
            (req.fingerprint, req.url) in eligible
            and not req.meta.get("_priority_next") and not req.meta.get("_api_pagination_generated")
            for req in batch
        ):
            # Count batches containing eligible peers, not URLs or causal wins.
            self._peer_batches += 1
            self._streak += 1
            return
        self._streak = 0

    def receipt(self) -> dict[str, str | int]:
        return {"policy": "bounded_ties_v1", "maximum": self.maximum,
                "peer_batches": self._peer_batches, "ordinary_turns": self._ordinary_turns}
