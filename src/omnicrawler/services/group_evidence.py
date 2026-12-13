"""Review whole-group leads in two user-declared independent, co-archived lists."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..core.archived_source import read_archived_source
from ..core.config import AppConfig
from ..core.models import CrawlRequest
from ..pipeline._run import _comparison_scope
from ..templates.capture import config_digest
from .delivery_views import load_unique_json

_BYTES = 1_048_576
_CONTEXT = ("scope_key", "period_key", "entity_grain", "lineage_key")
_FIELDS = {*_CONTEXT, "group_key", "member_key", "participation"}


def _checkpoint(db: sqlite3.Connection, run: str, stage: str, key: str) -> dict[str, Any]:
    row = db.execute(
        "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage=? AND idempotency_key=? "
        "AND status='succeeded' AND length(CAST(payload_json AS BLOB))<=?", (run, stage, key, 2 * _BYTES),
    ).fetchone()
    data = load_unique_json(row[0]) if row else None
    if not isinstance(data, dict):
        raise ValueError
    return data


def _rows(
    config: AppConfig, db: sqlite3.Connection, run: str, response: dict[str, Any], name: str,
) -> list[dict[str, str]]:
    # Derive the declared import URI, not the current input file's contents or metadata.
    if not isinstance(name, str) or Path(name).name != name or not name.lower().endswith(".json"):
        raise ValueError
    url = (config.path.parent / name).as_uri()
    key = CrawlRequest(url).fingerprint
    if (response["request_fingerprint"] != key or response["url"] != url or response["final_url"] != url
            or response["status_code"] != 200 or response["content_type"] != "application/json"):
        raise ValueError
    observation = _checkpoint(db, run, "record_observation", key)
    observed = observation.get("records")
    if (observation.get("content_sha256") != response["content_sha256"] or observation.get("final_url") != url
            or not isinstance(observed, list) or not 1 <= len(observed) <= 2000):
        raise ValueError
    workspace = config.workspace.resolve()
    archived, _ = read_archived_source(
        workspace / "raw", workspace, response, min(_BYTES, config.section("http")["max_response_bytes"]),
        label="JSON", suffixes={".json"},
    )
    rows = load_unique_json(archived.body)
    if not isinstance(rows, list) or len(rows) != len(observed):
        raise ValueError
    for row, receipt in zip(rows, observed, strict=True):
        if (not isinstance(row, dict) or row.keys() != _FIELDS or receipt.get("data") != row
                or receipt.get("record_type") != "json_item" or receipt.get("source_url") != url
                or row["participation"] not in ("included", "excluded", "unknown")):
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
    return rows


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
        source = config.section("source")
        files = source.get("local_files")
        if (config.source_kind != "file" or source.get("local_root") or not isinstance(files, list)
                or len(files) != 2 or config.section("storage")["objects"].get("backend") != "local"):
            raise ValueError
        task_id = str(config.section("project").get("task_id", ""))
        task_key = "id:" + task_id if task_id else "legacy:" + config.project_name
        finished = db.execute(
            "SELECT 1 FROM runs JOIN run_identities USING(run_id) "
            "WHERE run_id=? AND task_key=? AND status='succeeded' AND finished_at IS NOT NULL", (run, task_key),
        ).fetchone()
        setup = _checkpoint(db, run, "setup", "setup")
        if (not finished or setup.get("config_sha256") != config_digest(config)
                or setup.get("comparison_scope") != _comparison_scope(config)):
            raise ValueError
        sources = db.execute(
            "SELECT request_fingerprint, url, final_url, status_code, content_type, charset, size_bytes, "
            "content_sha256, raw_path FROM responses WHERE run_id=? LIMIT 3", (run,),
        ).fetchall()
        by_url = {row["url"]: dict(row) for row in sources}
        if len(sources) != 2 or len(by_url) != 2 or sources[0]["content_sha256"] == sources[1]["content_sha256"]:
            raise ValueError
        lists = [_rows(config, db, run, by_url[(config.path.parent / name).as_uri()], name) for name in files]
        result = _review(lists[selection[0] - 1], lists[selection[1] - 1])
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        # Never include input names, field values, archive paths or decoder messages.
        result = {"status": "unknown", "reason": "unverified_or_incomparable", "groups": [], "truncated": False}
    return {**report, **result}
