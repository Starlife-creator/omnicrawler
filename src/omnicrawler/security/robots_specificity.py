"""Tighten legacy first-match robots decisions; never turn a denial into an allow."""
from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import unquote_to_bytes
from urllib.robotparser import RobotFileParser


def _specific_order(original: list[str]) -> list[str] | None:
    """Only reorder path directives in the same group, never across user-agent or blank lines."""
    ordered: list[str] | None = None
    rules: list[tuple[int, int, bool]] = []

    def flush() -> None:
        nonlocal ordered
        shortest_allow: int | None = None
        for _, length, allow in rules:
            if allow:
                shortest_allow = length if shortest_allow is None else min(shortest_allow, length)
            elif shortest_allow is not None and length > shortest_allow:
                # Reuse urllib to parse and match both views, including UA
                # selection and URL normalization. No second HTTP request.
                if ordered is None:
                    ordered = original.copy()
                for slot, rule in zip(rules, sorted(rules, key=lambda r: -r[1]), strict=True):
                    ordered[slot[0]] = original[rule[0]]
                break
        rules.clear()

    for i, line in enumerate(original):
        field, sep, path = line.partition("#")[0].partition(":")
        name = field.strip().casefold()
        if not line.strip() or (sep and name == "user-agent"):
            flush()
        elif sep and name in {"allow", "disallow"}:
            rules.append((i, len(unquote_to_bytes(path.strip())), name == "allow"))
    flush()
    return ordered


class ConservativeRobots(RobotFileParser):
    """Apply both the original policy and its longest-path-first ordering."""

    _specific: RobotFileParser | None = None

    def parse(self, lines: Iterable[str]) -> None:
        source = list(lines)
        super().parse(source)
        specific = _specific_order(source)
        self._specific = None
        if specific is not None:
            self._specific = RobotFileParser()
            self._specific.parse(specific)

    def can_fetch(self, useragent: str, url: str) -> bool:
        return super().can_fetch(useragent, url) and (
            self._specific is None or self._specific.can_fetch(useragent, url)
        )
