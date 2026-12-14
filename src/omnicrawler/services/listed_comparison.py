"""Compare two explicitly listed annual domains, not the site's unseen population."""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from ..core.config import AppConfig
from .paired_evidence import read_local_snapshot

_Row = dict[str, str]
_Identity = tuple[str, str]
_SCOPE = ("scope_key", "method_key", "entity_grain")
_MEMBER = {*_SCOPE, "period_key", "member_key"}
_FACT = {*_MEMBER, "roster_sha256", "participation", "review"}
_UNKNOWN = {"none", "unknown", "null", "na", "true", "false", "all", "unspecified", "tbd"}

# Store clocks use at most microseconds. fromisoformat alone can truncate a
# later receipt into the window or normalize an invalid +00:60 into +01:00.
_CLOCK = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?:Z|[+-][0-9]{2}(?::?[0-5][0-9])?)"
)


def _identity(row: _Row, scope: _Row, fields: set[str]) -> _Identity:
    if row.keys() != fields or any(row[k] != scope[k] for k in _SCOPE):
        raise ValueError
    for key in (*_SCOPE, "member_key"):
        value = row[key]
        if value in _UNKNOWN or not re.fullmatch(r"[a-z][a-z0-9_.:-]{0,95}", value):
            raise ValueError
    period = row["period_key"]
    if not re.fullmatch(r"[1-9][0-9]{3}", period):
        raise ValueError
    return period, row["member_key"]


def _bound(
    period: str, members: dict[_Identity, list[int]], observed: dict[_Identity, list[tuple[int, str]]],
) -> dict[str, Any]:
    lower = excluded = 0
    witnesses = []
    for key, indices in members.items():
        if key[0] != period:
            continue
        readings = observed.get(key, [])
        states = {value for _, value in readings}
        if not readings:
            state = "unobserved"
        elif {"included", "excluded"} <= states:
            state = "conflict"
        elif states == {"included"}:
            lower += 1
            state = "included"
        elif states == {"excluded"}:
            excluded += 1
            state = "excluded"
        else:
            state = "uncertain"
        witnesses.append({"roster_rows": indices, "observation_rows": [i for i, _ in readings], "state": state})
    upper = len(witnesses) - excluded
    return {"lower": lower, "upper": upper, "excluded": excluded, "unresolved": upper - lower,
            "witnesses": witnesses}


def _compare(roster: list[_Row], facts: list[_Row], digest: str) -> dict[str, Any]:
    members: dict[_Identity, list[int]] = defaultdict(list)
    observed: dict[_Identity, list[tuple[int, str]]] = defaultdict(list)
    for index, row in enumerate(roster, 1):
        members[_identity(row, roster[0], _MEMBER)].append(index)
    years = sorted({period for period, _ in members})
    if len(years) != 2 or int(years[1]) - int(years[0]) != 1:
        raise ValueError
    for index, row in enumerate(facts, 1):
        key = _identity(row, roster[0], _FACT)
        if (key not in members or row["roster_sha256"] != digest
                or row["participation"] not in {"included", "excluded", "unknown"}
                or row["review"] not in {"verified", "unverified", "inflight", "failed"}):
            raise ValueError
        state = row["participation"] if row["review"] == "verified" else "unknown"
        observed[key].append((index, state))
    earlier, later = (_bound(year, members, observed) for year in years)
    if later["upper"] < earlier["lower"]:
        status = "fewer_in_list"
    elif later["lower"] >= earlier["upper"]:
        status = "not_fewer_in_list"
    else:
        status = "unresolved"
    return {"status": status, "earlier": earlier, "later": later,
            "later_upper_lt_earlier_lower": later["upper"] < earlier["lower"],
            "later_lower_ge_earlier_upper": later["lower"] >= earlier["upper"]}


def _snapshot_year(db: sqlite3.Connection, run: str, finished: str) -> int:
    """Check just this annual comparison, within the same read transaction as the pair."""
    clocks = db.execute(
        "SELECT started_at, fetched_at FROM runs JOIN responses USING(run_id) WHERE run_id=? LIMIT 3",
        (run,),
    ).fetchall()
    if len(clocks) != 2:
        raise ValueError
    stamps = (clocks[0][0], clocks[0][1], clocks[1][1], finished)
    if any(not isinstance(stamp, str) or not _CLOCK.fullmatch(stamp)
           or stamp.endswith(("-00:00", "-0000", "-00")) for stamp in stamps):
        raise ValueError
    # The files may arrive in either order, including at identical instants.
    start, first, second, end = (datetime.fromisoformat(stamp) for stamp in stamps)
    if end > datetime.now(UTC) or not (start <= first <= end and start <= second <= end):
        raise ValueError
    return end.astimezone(UTC).year


def compare_listed(
    config: AppConfig, db: sqlite3.Connection, run: str, selection: tuple[int, int],
) -> dict[str, Any]:
    """The denominator is only the IDs in these bytes; no stop, completeness or delivery decision."""
    try:
        roster, facts, finished, roster_hash, fact_hash = read_local_snapshot(config, db, run, selection)
        year = _snapshot_year(db, run, finished)
        result = _compare(roster, facts, roster_hash)
        if any(int(row["period_key"]) > year for row in roster):
            raise ValueError
        result.update(roster_sha256=roster_hash, observations_sha256=fact_hash)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        result = {"status": "unresolved", "reason": "unverified_or_incomparable"}
    return {"roster": selection[0], "observations": selection[1],
            "scope": "listed_ids_only", "source_review": "declared_only", **result}
