"""Offline, one-source proposal for a revised agenda. Never dispatch or assert that a meeting took place."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from ..core.config import AppConfig
from ..pipeline._run import _comparison_scope
from ..security.redaction import redact_log_text
from ..state.field_observations import FieldHistory, _Page, field_instant
from ..templates.capture import config_digest
from .column_preview import _column_snapshot, _digest
from .delivery_branches import _check_parent
from .delivery_views import load_unique_json
from .event_history import _contract, _documents, _read_history

_JSON = dict[str, Any]
_KEYS = ("event", "lot")
_FIELDS = {*_KEYS, "phase", "revision", "agenda"}
_POLICY = {*_KEYS, "version", "material", "source_file", "earliest_at", "latest_at",
           "interval_seconds", "cost_per_check", "budget"}
_CLOCK = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
                    r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))")


def _require(condition: object) -> None:
    if not condition:
        raise ValueError


def _instant(value: str) -> datetime:
    _require(isinstance(value, str) and _CLOCK.fullmatch(value))
    return field_instant(value)


def _id(value: str) -> str:
    _require(isinstance(value, str) and re.fullmatch(r"[\w-][\w.-]{0,63}", value))
    return value


def _policy(config: AppConfig) -> _JSON:
    # Stored before the *first* run, bound by its full config digest. Never take policy from the source.
    policy = config.section("task")["agenda_watch"]
    _require(isinstance(policy, dict) and policy.keys() == _POLICY and type(policy["version"]) is int
             and policy["version"] == 1 and policy["material"] == "revised_agenda"
             and [policy["source_file"]] == config.section("source").get("local_files")
             and config.section("outputs").get("privacy") is None
             and config.section("extract")["fields"].keys() == _FIELDS)
    for key in _KEYS:
        _id(policy[key])
    for field in ("phase", "revision", "agenda"):
        _require(_contract(config, field)[1] == _KEYS)
    _require(all(type(policy[k]) is int for k in ("interval_seconds", "cost_per_check", "budget"))
             and 60 <= policy["interval_seconds"] <= 86400
             and 1 <= policy["cost_per_check"] <= policy["budget"] <= 10000
             and timedelta(0) < _instant(policy["latest_at"]) - _instant(policy["earliest_at"]) <= timedelta(days=31))
    return policy


def _seal(
    db: sqlite3.Connection, config: AppConfig, page: _Page, prior: datetime | None,
) -> tuple[datetime, datetime, str]:
    """Check the saved JSONL receipt, not today's possibly overwritten output file."""
    run = page.run_id
    _require(_check_parent(db, config, run) == "matched_setup")
    row = db.execute(
        "SELECT r.started_at,r.finished_at,r.summary_json,e.result_json,e.updated_at,s.payload_json,s.updated_at "
        "FROM runs r JOIN export_commits e USING(run_id) JOIN stage_checkpoints s USING(run_id,idempotency_key) "
        "WHERE r.run_id=? AND e.idempotency_key=? AND e.exporter='default' AND e.status='succeeded' "
        "AND s.stage='export_input' AND s.status='succeeded' AND length(CAST(s.payload_json AS BLOB))<=1048576",
        (run, run + ":export:default"),
    ).fetchone()
    _require(row is not None)
    summary, committed, receipt = (load_unique_json(row[i]) for i in (2, 3, 5))
    _require(summary["records"] == committed["records"] == 1
             and summary["export"].pop("plugin_exporters") == {} and _digest(summary["export"]) == _digest(committed)
             and committed["responses"] == 1 and committed["errors"] == 0
             and committed["files"]["jsonl"] == str(config.workspace / "output" / "records.jsonl")
             and re.fullmatch("[0-9a-f]{64}", receipt["fingerprint"]))
    record, = db.execute("SELECT * FROM records WHERE run_id=? LIMIT 2", (run,))
    item = dict(record)
    # Same native, unedited, unmasked, one-row JSONL contract as the default exporter.
    data, evidence = (load_unique_json(item.pop(key)) for key in ("data_json", "evidence_json"))
    item.update(source_url=redact_log_text(item["source_url"]), data=data, evidence=evidence)
    raw = (json.dumps(item, ensure_ascii=False, allow_nan=False) + os.linesep).encode()
    digest = hashlib.sha256(raw).hexdigest()
    _require(receipt["output_receipts"]["records.jsonl"] == {"sha256": digest, "size": len(raw)})
    # Native uninterrupted runs have exactly these two state transitions. A final timestamp
    # without the independent finish event and the same original summary cannot decide lateness.
    begin, end = db.execute(
        "SELECT from_state,to_state,reason,created_at,details_json FROM run_state_events "
        "WHERE run_id=? ORDER BY id LIMIT 3", (run,),
    )
    _require(begin[:3] == ("pending", "running", "start") and begin[4] == "{}"
             and end[:3] == ("running", "succeeded", "finish") and end[4] == row[2])
    # The rule must already have been bound before observation. The delivery step must surround
    # the commit and its export-input checkpoint, not just reference the same successful run.
    delivery, setup = db.execute(
        "SELECT stage,idempotency_key,status,updated_at,payload_json FROM stage_checkpoints "
        "WHERE run_id=? AND stage IN ('setup','export') ORDER BY stage LIMIT 3", (run,),
    )
    _require(setup[:3] == ("setup", "setup", "succeeded")
             and delivery[:3] == ("export", "step:delivery", "succeeded"))
    step = load_unique_json(delivery[4])
    _require(step["step_id"] == "export:delivery" and type(step["records"]) is int and step["records"] == 1)
    times = [_instant(t) for t in (row[0], begin[3], setup[3], page.fetched_at, item["created_at"],
                                   step["started_at"], committed["exported_at"], row[4], row[6],
                                   step["finished_at"], delivery[3], row[1], end[3])]
    _require(times == sorted(times) and (prior is None or times[0] > prior))
    return times[-2], times[-1], digest


def _observations(db: sqlite3.Connection, config: AppConfig, rule: _JSON, before: str, after: str) -> list[_JSON]:
    # Run the original event checks on the same immutable snapshot. In addition, require direct
    # source and export evidence for BOTH the revision and the material, not just the phase.
    report = _read_history(db, config, before, after, "phase")
    track, = report["tracks"]
    ids = tuple(source["run_id"] for source in report["sources"])
    url = (config.path.parent / rule["source_file"]).as_uri()
    history = FieldHistory(db, _contract(config, "phase")[0], _comparison_scope(config), _KEYS, after, config.workspace)
    pages = history.clock_pages(before, url, run_window=ids)
    observations = []
    last = None
    for page, point, source in zip(reversed(pages), track["history"], report["sources"], strict=True):
        _require(page.run_id == point["run_id"] == source["run_id"] and point["state"] == "observed")
        (kind, key), = page.records
        row = page.records[kind, key]
        original, = _documents(db, config, page)
        _require(key == track["identity"] and all(row[k] == rule[k] for k in _KEYS)
                 and row.keys() == _FIELDS and _digest(original) == _digest(row))
        proof = history.field_times([page], page.run_id, url, kind, key, row, row, set(),
                                    direct_rules=config.section("extract")["fields"])
        _require(proof.keys() == _FIELDS)
        at, last, seal = _seal(db, config, page, last)
        _require(not at <= _instant(rule["latest_at"]) < last)
        revision = row["revision"]
        _require(revision.keys() == {"id", "start_at", "replaces"})
        _id(revision["id"])
        observations.append({"stage": point["stage"], "stage_version": point["version"],
                             "revision": revision, "agenda": row["agenda"], "at": at,
                             "source": {**source, "sealed_at": at.isoformat(), "finish_event_at": last.isoformat(),
                                        "jsonl_sha256": seal}})
    return observations


def _subject(title: str) -> bool:
    """Only plain agenda subjects, not URIs, paths, markup, file names or bare identifiers."""
    if not isinstance(title, str) or len(title) > 256:
        return False
    if re.fullmatch(r"[\u3400-\u4dbf\u4e00-\u9fff0-9]+", title):
        return sum(not ch.isdigit() for ch in title) >= 2
    return bool(re.fullmatch(r"(?:[A-Za-z]+|[0-9]+)(?: (?:[A-Za-z]+|[0-9]+))+", title)
                and sum(word.isalpha() for word in title.split()) >= 2)


def _agenda(doc: _JSON, rule: _JSON, revision: _JSON, old: str | None) -> str:
    # A link, headline, status alone, or a calendar guess is not an archived agenda.
    _require(doc.keys() == {*_KEYS, "id", "kind", "status", "revision", "start_at", "replaces", "items"}
             and doc["kind"] == ("agenda" if old is None else rule["material"]) and doc["status"] == "published"
             and doc["revision"] == revision["id"] and doc["start_at"] == revision["start_at"]
             and doc["replaces"] == old and doc["id"] != old and all(doc[k] == rule[k] for k in _KEYS))
    items = doc["items"]
    _require(isinstance(items, list) and 1 <= len(items) <= 64)
    for item in items:
        _require(item.keys() == {"id", "title"} and _subject(item["title"]))
    _require(len({_id(item["id"]) for item in items}) == len(items))
    return _id(doc["id"])


def _proposal(config: AppConfig, rule: _JSON, events: list[_JSON]) -> _JSON:
    baseline = events[0]
    previous = baseline["revision"]
    _require(baseline["stage"] == "scheduled" and previous["replaces"] is None
             and _instant(previous["start_at"]) > baseline["at"])
    old = _agenda(baseline["agenda"], rule, previous, None)
    earliest, latest = _instant(rule["earliest_at"]), _instant(rule["latest_at"])
    seen = {previous["id"]}
    intents: list[_JSON] = []
    matched = None
    for i, event in enumerate(events[1:], 1):
        revision, doc, at = event["revision"], event["agenda"], event["at"]
        if event["stage"] == "withdrawn":
            _require(i == len(events) - 1 and intents and revision == previous and doc is None and matched is None)
            intents[-1].update(state="withdrawn", stopped_by=event["source"]["run_id"])
            break
        _require(event["stage"] == "postponed")
        if revision != previous:
            # An explicit linked postponement can supersede another with the SAME #14 stage label.
            _require(matched is None and doc is None and revision["id"] not in seen
                     and revision["replaces"] == previous["id"] and at <= latest < _instant(revision["start_at"])
                     and at < _instant(previous["start_at"]) < _instant(revision["start_at"]))
            seen.add(revision["id"])
            previous = revision
            key = _digest([config_digest(config), event["stage_version"], revision, rule["material"]])
            if intents:
                intents[-1].update(state="superseded", superseded_by=key)
            intents.append({"id": key, "state": "waiting", "stage_version": event["stage_version"],
                            "revision_sha256": _digest(revision), "trigger_run": event["source"]["run_id"],
                            "next_check_at": None})
        else:
            _require(intents)
            if doc is None:
                _require(matched is None)
                continue
            _agenda(doc, rule, revision, old)
            if matched is not None:
                _require(doc == matched)
                continue
            _require(_instant(event["source"]["observed_at"]) >= earliest)
            matched = doc
            intents[-1].update(state="matched" if at <= latest else "expired_no_timely_evidence",
                               material={"run_id": event["source"]["run_id"], "late": at > latest,
                                         "first_observed_at": event["source"]["observed_at"],
                                         "first_verified_at": at.isoformat(), "sha256": _digest(doc)})
    as_of = events[-1]["at"]
    limit = rule["budget"] // rule["cost_per_check"]
    active = intents[-1]
    if active["state"] == "waiting":
        # One shared ceiling for every revision. These are hypothetical slots, never billed checks.
        step = timedelta(seconds=rule["interval_seconds"])
        start = max(earliest, events[1]["at"] + step)
        index = max(0, (as_of - start) // step + 1)
        due = start + step * index
        if as_of > latest:
            active.update(state="expired_no_timely_evidence")
        elif index >= limit or due > latest:
            active.update(state="no_future_slot")
        else:
            active.update(next_check_at=due.isoformat(), proposed_slot=index + 1)
    return {"status": "agenda_preview", "as_of": as_of.isoformat(), "material_kind": rule["material"],
            "source_fingerprint": baseline["source"]["request_fingerprint"], "identity_fields": list(_KEYS),
            "stop_on": ["superseded", "withdrawn", "matched", "expired_no_timely_evidence", "no_future_slot"],
            "rule_sha256": _digest(rule), "rule_version": rule["version"], "source_kind": "local_json",
            "identity_sha256": _digest([rule[k] for k in _KEYS]), "baseline_agenda_sha256": _digest(baseline["agenda"]),
            "earliest_at": rule["earliest_at"], "latest_at": rule["latest_at"], "check_limit": limit,
            "interval_seconds": rule["interval_seconds"], "budget": rule["budget"], "cost_per_check": rule["cost_per_check"],
            "intents": intents, "sources": [event["source"] for event in events]}


def preview_agenda(config: AppConfig, before: str, after: str) -> _JSON:
    """Read-only historical evidence, not a job, permission, source authentication or fact."""
    report: _JSON = {"profile": "revised_agenda_v1", "execution_authorized": False, "applied": False,
                     "network_requests": 0, "notifications_sent": 0, "scheduled": False,
                     "source_identity_authenticated": False, "forecast_only": True}
    reason = "unsupported_agenda_rule"
    try:
        rule = _policy(config)
        reason = "unverified_agenda_receipts"
        with _column_snapshot(config) as db:
            observations = _observations(db, config, rule, before, after)
        reason = "unverified_agenda_chain"
        result = _proposal(config, rule, observations)
    except (OSError, sqlite3.Error, TypeError, ValueError, LookupError, AttributeError, RuntimeError, OverflowError):
        return {**report, "status": "needs_review", "reason": reason, "intents": [], "sources": []}
    return {**report, **result}
