"""Review whole-group leads in two user-declared independent, co-archived lists."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any

from ..core.config import AppConfig
from .paired_evidence import read_local_pair

_CONTEXT = ("scope_key", "period_key", "entity_grain", "lineage_key")
_FIELDS = {*_CONTEXT, "group_key", "member_key", "participation"}


def _validate(rows: list[dict[str, str]]) -> None:
    for row in rows:
        if row.keys() != _FIELDS or row["participation"] not in ("included", "excluded", "unknown"):
            raise ValueError
        for field, value in row.items():
            if field == "participation":
                continue
            if field == "member_key" and value == "" and row["participation"] != "included":
                continue  # e.g. an explicitly empty stall, not an entity.
            if (not isinstance(value, str) or not value.isprintable() or value != value.strip()
                    or not 1 <= len(value) <= 128 or value.casefold() in {"-", "unknown", "null", "n/a"}):
                raise ValueError
    if any(len({row[field] for row in rows}) != 1 for field in _CONTEXT):
        raise ValueError


def _review(primary: list[dict[str, str]], reference: list[dict[str, str]]) -> dict[str, Any]:
    if (any(primary[0][key] != reference[0][key] for key in _CONTEXT[:-1])
            or primary[0]["lineage_key"].casefold() == reference[0]["lineage_key"].casefold()):
        raise ValueError

    def admitted(rows: list[dict[str, str]]) -> set[tuple[str, str]]:
        pairs = {(r["group_key"], r["member_key"]) for r in rows}
        return pairs - {(r["group_key"], r["member_key"]) for r in rows if r["participation"] != "included"}

    present = admitted(primary)
    if not present.intersection(admitted(reference)):
        raise ValueError  # No common, uncontested membership to anchor the comparison.
    confirmed = {group for group, _ in present}
    listed: dict[str, int] = {}
    for position, row in enumerate(primary, 1):
        listed.setdefault(row["group_key"], position)
    places: dict[str, set[str]] = defaultdict(set)
    for row in (*primary, *reference):
        places[row["member_key"]].add(row["group_key"])
    groups: dict[str, list[tuple[int, dict[str, str]]]] = defaultdict(list)
    for position, row in enumerate(reference, 1):
        if row["group_key"] not in confirmed:
            groups[row["group_key"]].append((position, row))
    leads: list[dict[str, Any]] = []
    for group, items in groups.items():
        number = items[0][0]
        state = "unknown"
        if group in listed:
            reason = "primary_unresolved"
        elif unresolved := next((i for i, item in items if item["participation"] != "included"), None):
            number, reason = unresolved, "participation_unresolved"
        else:
            reason = "membership_elsewhere"
            for ordinal, item in items:
                if places[item["member_key"]] == {group}:
                    number, state, reason = ordinal, "pending", "group_not_observed"
                    break
        lead: dict[str, Any] = {"reference_row": number, "state": state, "reason": reason}
        if group in listed:
            lead["primary_row"] = listed[group]
        leads.append(lead)
    leads.sort(key=lambda item: (item["state"] != "pending", item["reference_row"]))
    pending = any(lead["state"] == "pending" for lead in leads)
    return {
        "status": "pending_review" if pending else "unknown" if leads else "no_group_signal",
        "groups": leads[:100], "truncated": len(leads) > 100,
    }


def compare_lists(
    config: AppConfig, db: sqlite3.Connection, run: str, selection: tuple[int, int],
) -> dict[str, Any]:
    """Same read transaction as coverage. The caller, not a hostname, declares independence."""
    report = {
        "primary": selection[0], "reference": selection[1], "independence": "declared_only",
        "scope": "Two archived lists only. Check omissions, membership and timing; no entity total is inferred.",
    }
    try:
        primary, reference, _ = read_local_pair(config, db, run, selection)
        _validate(primary)
        _validate(reference)
        result = _review(primary, reference)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        # Never include input names, field values, archive paths or decoder messages.
        result = {"status": "unknown", "reason": "unverified_or_incomparable", "groups": [], "truncated": False}
    return {**report, **result}
