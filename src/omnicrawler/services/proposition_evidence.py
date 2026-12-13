"""Evaluate an explicit finite universal claim over two archived, reviewed local tables."""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from ..core.config import AppConfig
from .paired_evidence import read_local_pair

_CONTEXT = ("subject_key", "variant_key", "region_key", "method_key")
_CLAIM = {*_CONTEXT, "channel_key", "quantifier", "expected_value", "counterexample_value", "window_start", "as_of"}
_FACT = {*_CONTEXT, "channel_key", "lineage_key", "observed_at", "valid_until", "review", "value"}
_TIMES = {"window_start", "as_of", "observed_at", "valid_until"}
_Keyed = dict[str, str]


def _time(value: str) -> datetime:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        raise ValueError
    return datetime.fromisoformat(value)


def _validate(row: _Keyed, fields: set[str]) -> None:
    if row.keys() != fields:
        raise ValueError
    for name in fields - _TIMES:
        value = row[name]
        if name == "value" and row["review"] == "unavailable" and value == "":
            continue
        if (not re.fullmatch(r"[a-z0-9][a-z0-9_.:-]{0,95}", value)
                or value in {"unknown", "none", "null", "na", "true", "false"}):
            raise ValueError


def _decide(rows: list[tuple[int, _Keyed]], origins: dict[str, set[str]], proposition: _Keyed) -> tuple[str, list[int]]:
    if not rows:
        return "no_matching_observation", []
    examples: dict[str, int] = {}
    witness = 0
    uncertain: tuple[str, list[int]] | None = None
    expected, contrary = proposition["expected_value"], proposition["counterexample_value"]
    for number, row in rows:
        verified = row["review"] == "verified" and row["value"] in {expected, contrary}
        if verified:
            # A copied contrary reading may expose a conflict, never prove independent coverage.
            examples.setdefault(row["value"], number)
        if len(origins[row["lineage_key"]]) > 1:
            uncertain = uncertain or ("shared_lineage", [number])
        elif not verified:
            uncertain = uncertain or ("inconclusive", [number])
        elif row["value"] == contrary and not witness:
            witness = number
    if len(examples) > 1:
        return "conflict", sorted(examples.values())
    if witness:
        return "counterexample", [witness]
    if uncertain:
        return uncertain
    return "agreement", [examples[expected]]


def _review(claims: list[_Keyed], facts: list[_Keyed], finished: str) -> dict[str, Any]:
    # The domain is the list itself, never all existing channels or all discovered paths.
    proposition = claims[0]
    if not 1 <= len(claims) <= 100:
        raise ValueError
    for row in claims:
        _validate(row, _CLAIM)
        if any(row[key] != proposition[key] for key in _CLAIM - {"channel_key"}):
            raise ValueError
    start = _time(proposition["window_start"])
    instant = _time(proposition["as_of"])
    if (proposition["quantifier"] != "all" or len({c["channel_key"] for c in claims}) != len(claims)
            or proposition["expected_value"] == proposition["counterexample_value"]
            or not start <= instant <= datetime.fromisoformat(finished) <= datetime.now(UTC)):
        raise ValueError

    current: dict[str, list[tuple[int, _Keyed]]] = defaultdict(list)
    origins: dict[str, set[str]] = defaultdict(set)
    for index, row in enumerate(facts, 1):
        _validate(row, _FACT)
        observed, until = _time(row["observed_at"]), _time(row["valid_until"])
        if observed >= until or row["review"] not in {"verified", "unverified", "unavailable"}:
            raise ValueError
        if (any(row[key] != proposition[key] for key in _CONTEXT)
                or not start <= observed <= instant < until):
            continue
        current[row["channel_key"]].append((index, row))
        origins[row["lineage_key"]].add(row["channel_key"])

    channels = []
    reasons = set()
    for index, row in enumerate(claims, 1):
        reason, links = _decide(current[row["channel_key"]], origins, proposition)
        reasons.add(reason)
        channels.append({"claim_row": index, "reason": reason, "observation_rows": links})
    status = "unresolved"
    if "counterexample" in reasons:
        status = "refuted"
    elif "conflict" in reasons:
        status = "conflict"
    elif reasons == {"agreement"}:
        status = "supported_in_list"
    return {"status": status, "channels": channels}


def check_all(
    config: AppConfig, db: sqlite3.Connection, run: str, selection: tuple[int, int],
) -> dict[str, Any]:
    """Do not infer channel closure, independent origin, or current truth from imported rows."""
    try:
        result = _review(*read_local_pair(config, db, run, selection))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        result = {"status": "unresolved", "channels": [], "reason": "unverified_or_incomparable"}
    return {
        "claims": selection[0], "observations": selection[1], "scope": "listed_channels_at_as_of",
        "source_review": "declared_only", **result,
    }
