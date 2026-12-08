# SPDX-License-Identifier: MIT
"""Static compatible_core constraints, shared without importing the registry or a package.

The market accepts major.minor.patch, optionally with SemVer prerelease identifiers.
Each comma-separated clause is a requirement, never an alternative. No version is
inferred to exist or to have been tested on the host.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import total_ordering

_NUMBER = r"(0|[1-9][0-9]*)"
_VERSION_RE = re.compile(
    rf"{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
)
_CONSTRAINT_RE = re.compile(r"(>=|<=|==|~=|~|\^|>|<)?([0-9][^\s]*)")


@total_ordering
@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    pre: str = ""

    @classmethod
    def parse(cls, text: str) -> SemVer:
        match = _VERSION_RE.fullmatch(str(text).strip())
        if not match:
            raise ValueError(f"非法 semver 版本号: {text!r}（期望 major.minor.patch）")
        major, minor, patch, pre = match.groups()
        if pre and any(len(part) > 1 and part[0] == "0" and part.isdigit() for part in pre.split(".")):
            raise ValueError(f"非法 semver 预发布版本号（数字标识不能有前导零）: {text!r}")
        return cls(int(major), int(minor), int(patch), pre or "")

    def _precedence(self) -> tuple[int, int, int, bool, tuple[tuple[int, int, str], ...]]:
        # Numbers precede words; compare canonical digit strings by length, then
        # lexically (rc.2 < rc.10). A release follows all its prereleases.
        parts = self.pre.split(".") if self.pre else []
        identifiers = tuple((0, len(part), part) if part.isdigit() else (1, 0, part) for part in parts)
        return self.major, self.minor, self.patch, not self.pre, identifiers

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._precedence() < other._precedence()

    def __str__(self) -> str:
        base = f"{self.major}.{self.minor}.{self.patch}"
        return f"{base}-{self.pre}" if self.pre else base

    def successor(self) -> SemVer:
        """Smallest greater precedence in this grammar (build metadata is not supported)."""
        if self.pre:
            return SemVer(self.major, self.minor, self.patch, self.pre + ".0")
        return SemVer(self.major, self.minor, self.patch + 1, "0")


@dataclass(frozen=True)
class CoreRange:
    """Inclusive lower and exclusive upper by default; keep strict endpoints for contains()."""

    lower: SemVer | None
    upper: SemVer | None
    upper_inclusive: bool = False
    lower_exclusive: bool = False

    def contains(self, version: SemVer) -> bool:
        if self.lower is not None and (
            version < self.lower or (self.lower_exclusive and version == self.lower)
        ):
            return False
        return self.upper is None or version < self.upper or (self.upper_inclusive and version == self.upper)


def _parse_single(text: str) -> tuple[str, SemVer]:
    match = _CONSTRAINT_RE.fullmatch(text.strip())
    if not match:
        raise ValueError(f"非法核心版本约束片段: {text!r}")
    comparator, version = match.groups()
    return comparator or "==", SemVer.parse(version)


def parse_compatible_core(declared: str) -> CoreRange:
    if not isinstance(declared, str) or not declared.strip():
        raise ValueError("compatible_core 不能为空")
    # Tied lower bounds: exclusive (True) wins max(). Tied upper bounds:
    # exclusive (False) wins min(). Neither caret nor exact matches replace
    # constraints supplied by another clause.
    lowers: list[tuple[SemVer, bool]] = []
    uppers: list[tuple[SemVer, bool]] = []
    for part in declared.split(","):
        op, version = _parse_single(part)
        if op in (">", ">=", "==", "~=", "^", "~"):
            lowers.append((version, op == ">"))
        if op in ("<", "<=", "==", "~="):
            # Preserve the market's existing exact-match meaning for ~=.
            uppers.append((version, op != "<"))
        elif op == "~":
            uppers.append((SemVer(version.major, version.minor + 1, 0), False))
        elif op == "^":
            if version.major:
                limit = SemVer(version.major + 1, 0, 0)
            elif version.minor:
                limit = SemVer(0, version.minor + 1, 0)
            else:
                limit = SemVer(0, 0, version.patch + 1)
            uppers.append((limit, False))
    lower, lower_exclusive = max(lowers) if lowers else (None, False)
    upper, upper_inclusive = min(uppers) if uppers else (None, False)
    result = CoreRange(lower, upper, upper_inclusive, lower_exclusive)
    # Check the first admissible version, not only the numeric endpoints.
    # In particular, there is no SemVer between rc.1 and rc.1.0.
    first = lower or SemVer(0, 0, 0, "0")
    if lower_exclusive:
        first = first.successor()
    if not result.contains(first):
        raise ValueError(f"compatible_core 区间矛盾（没有满足全部条件的版本）: {declared!r}")
    return result


def core_version_satisfies(declared: str, current: str) -> bool:
    return parse_compatible_core(declared).contains(SemVer.parse(current))


def compatible_core_bounds(declared: str) -> tuple[str | None, str | None]:
    """Endpoint labels only. Use contains() to account for inclusive/exclusive bounds."""
    range_ = parse_compatible_core(declared)
    lower = str(range_.lower) if range_.lower is not None else None
    upper = str(range_.upper) if range_.upper is not None else None
    return lower, upper
