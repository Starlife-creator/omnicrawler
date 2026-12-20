"""Four persisted review intents: cell, frozen batch, candidate, long-term rule.

This module is a pure product-facing state engine.  It never edits the frozen
record/extraction rows; callers pass the immutable base record values and receive
an overlaid view. The append-only event log makes re-open and event replay equal.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from ..core.utils import json_text, utcnow

KINDS = frozenset({"activate", "cell", "batch", "candidate", "rule", "revoke"})

class StaleReviewError(ValueError):
    """Prepared suggestion belongs to an outdated project version."""

class DuplicateIntentError(ValueError):
    """The same operation/event id was already submitted."""

@dataclass(frozen=True)
class EffectiveRecord:
    record_id: str
    values: dict[str, Any]
    manual_fields: frozenset[str]
    rule_fields: frozenset[str]

@dataclass(frozen=True)
class EffectiveView:
    project: str
    version: str
    records: dict[str, EffectiveRecord]
    active_rules: tuple[dict[str, Any], ...]
    candidates: tuple[dict[str, Any], ...]
    event_count: int

def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)

def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()

def _matches(values: Mapping[str, Any], where: Mapping[str, Any] | None) -> bool:
    if not where:
        return True
    for key, wanted in where.items():
        if values.get(key) != wanted:
            return False
    return True

class EditIntentLedger:
    """Append-only persisted operations over immutable base records."""

    def __init__(self, state: Any):
        self.state = state
        with self.state._lock, self.state.conn:
            self.state.conn.execute(
                """CREATE TABLE IF NOT EXISTS review_intent_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL UNIQUE,
                    project TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    base_version TEXT NOT NULL,
                    target_op TEXT,
                    field TEXT,
                    targets_json TEXT NOT NULL,
                    value_json TEXT,
                    rule_json TEXT,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    details_json TEXT NOT NULL
                )"""
            )
            self.state.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_review_intent_project ON review_intent_events(project, seq)"
            )

    def _row(self, project: str, event_id: str) -> dict[str, Any] | None:
        row = self.state.conn.execute(
            "SELECT event_id FROM review_intent_events WHERE project=? AND event_id=?", (project, event_id)
        ).fetchone()
        return dict(row) if row is not None else None

    def current_version(self, project: str) -> str | None:
        row = self.state.conn.execute(
            "SELECT base_version FROM review_intent_events WHERE project=? AND kind='activate' ORDER BY seq DESC LIMIT 1",
            (project,),
        ).fetchone()
        return str(row["base_version"]) if row is not None else None

    def _append(self, *, event_id: str, project: str, kind: str, base_version: str,
                actor: str, reason: str, targets: tuple[str, ...] = (),
                field: str | None = None, value: Any = None, rule: dict[str, Any] | None = None,
                target_op: str | None = None, details: dict[str, Any] | None = None) -> dict[str, Any]:
        if not event_id.strip() or not project.strip() or not actor.strip():
            raise ValueError("event id, project and actor are required")
        if not base_version.strip():
            raise ValueError("base version is required")
        row = {
            "event_id": event_id, "project": project, "kind": kind, "base_version": base_version,
            "target_op": target_op, "field": field, "targets": list(targets),
            "value": value, "rule": rule, "actor": actor, "reason": reason,
            "created_at": utcnow(), "details": details or {},
        }
        try:
            with self.state._lock, self.state.conn:
                self.state.conn.execute(
                    "INSERT INTO review_intent_events(event_id,project,kind,base_version,target_op,field,"
                    "targets_json,value_json,rule_json,actor,reason,created_at,details_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (event_id, project, kind, base_version, target_op, field, json_text(tuple(targets)),
                     json_text(value), json_text(rule) if rule is not None else None, actor, reason,
                     row["created_at"], json_text(row["details"])),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateIntentError(f"operation already submitted: {event_id}") from exc
        return row

    def activate(self, project: str, version: str, *, snapshot: Any, event_id: str | None = None,
                 actor: str = "host") -> None:
        if not version.strip():
            raise ValueError("version is required")
        if self.current_version(project) == version:
            return
        self._append(event_id=event_id or f"activate:{project}:{version}:{_digest(snapshot)[:16]}",
                     project=project, kind="activate", base_version=version, actor=actor,
                     reason="project version activated", details={"snapshot_sha256": _digest(snapshot)})

    def propose(self, *, op_id: str, kind: str, project: str, base_version: str,
                actor: str, reason: str = "", field: str | None = None,
                targets: tuple[str, ...] = (), value: Any = None,
                rule: dict[str, Any] | None = None) -> dict[str, Any]:
        if kind not in {"cell", "batch", "candidate", "rule"}:
            raise ValueError("unsupported review intent")
        if not field or not field.strip():
            raise ValueError("field is required")
        current = self.current_version(project)
        if current != base_version:
            raise StaleReviewError("stale suggestion: project version changed")
        if kind in {"cell", "batch"} and not targets:
            raise ValueError("record target is required")
        if kind == "cell" and len(targets) != 1:
            raise ValueError("cell intent targets exactly one record")
        if kind == "rule" and (not isinstance(rule, dict) or not rule.get("scope")):
            raise ValueError("long-term rule needs an explicit scope")
        if kind == "candidate" and (not isinstance(rule, dict) or not rule):
            raise ValueError("candidate needs a rule payload")
        return self._append(event_id=op_id, project=project, kind=kind, base_version=base_version,
                            actor=actor, reason=reason, field=field, targets=tuple(targets),
                            value=value, rule=rule)

    def revoke(self, *, event_id: str, project: str, target_op: str, actor: str,
               reason: str = "", base_version: str | None = None) -> dict[str, Any]:
        version = base_version or self.current_version(project)
        if version is None:
            raise ValueError("project has no active version")
        rows = self.events(project)
        known = next((row for row in rows if row["event_id"] == target_op), None)
        if known is None:
            raise KeyError(f"unknown review operation: {target_op}")
        if known["kind"] == "activate":
            raise ValueError("cannot revoke a version activation")
        existing = next((row for row in rows if row["kind"] == "revoke" and row["target_op"] == target_op), None)
        if existing is not None:
            return existing
        return self._append(event_id=event_id, project=project, kind="revoke", base_version=version,
                            actor=actor, reason=reason, target_op=target_op)

    def events(self, project: str) -> list[dict[str, Any]]:
        output = []
        for row in self.state.conn.execute(
            "SELECT * FROM review_intent_events WHERE project=? ORDER BY seq", (project,),
        ).fetchall():
            item = dict(row)
            output.append({**item, "targets": tuple(json.loads(item["targets_json"])),
                           "value": json.loads(item["value_json"]) if item["value_json"] is not None else None,
                           "rule": json.loads(item["rule_json"]) if item["rule_json"] is not None else None,
                           "details": json.loads(item["details_json"])})
        return output

    def view(self, project: str, base_records: Mapping[str, Mapping[str, Any]],
             scopes: Mapping[str, str] | None = None) -> EffectiveView:
        events = self.events(project)
        version_row = next((row for row in reversed(events) if row["kind"] == "activate"), None)
        version = version_row["base_version"] if version_row is not None else "unversioned"
        revoked = {row["target_op"] for row in events if row["kind"] == "revoke" and row["target_op"]}
        manual: dict[str, dict[str, Any]] = {}
        manual_fields: dict[str, set[str]] = {}
        candidates: list[dict[str, Any]] = []
        rules: list[dict[str, Any]] = []
        for row in events:
            if row["event_id"] in revoked and row["kind"] != "revoke":
                continue
            if row["kind"] in {"cell", "batch"}:
                for record_id in row["targets"]:
                    if record_id in base_records:
                        manual.setdefault(record_id, {})[row["field"]] = copy.deepcopy(row["value"])
                        manual_fields.setdefault(record_id, set()).add(row["field"])
            elif row["kind"] == "candidate":
                candidates.append({"event_id": row["event_id"], "field": row["field"],
                                   "rule": copy.deepcopy(row["rule"]), "value": row["value"]})
            elif row["kind"] == "rule":
                rules.append({"event_id": row["event_id"], "field": row["field"],
                              "rule": copy.deepcopy(row["rule"]), "value": row["value"]})
        effective: dict[str, EffectiveRecord] = {}
        for record_id, raw in base_records.items():
            values = copy.deepcopy(dict(raw))
            rule_fields: set[str] = set()
            scope = (scopes or {}).get(record_id, raw.get("scope") if isinstance(raw, Mapping) else None)
            for item in rules:
                rule = item["rule"] or {}
                if rule.get("scope") != scope:
                    continue
                if not _matches(raw, rule.get("where")):
                    continue
                if item["field"] in manual_fields.get(record_id, set()):
                    continue
                values[item["field"]] = copy.deepcopy(item["value"] if "value" in rule else item["value"])
                rule_fields.add(item["field"])
            for field_name, value in manual.get(record_id, {}).items():
                values[field_name] = copy.deepcopy(value)
            effective[record_id] = EffectiveRecord(record_id, values,
                                                   frozenset(manual_fields.get(record_id, set())),
                                                   frozenset(rule_fields))
        return EffectiveView(project, version, effective, tuple(rules), tuple(candidates), len(events))

    def snapshot_digest(self, project: str, base_records: Mapping[str, Mapping[str, Any]],
                        scopes: Mapping[str, str] | None = None) -> str:
        view = self.view(project, base_records, scopes)
        canonical = {rid: {"values": item.values, "manual": sorted(item.manual_fields),
                           "rule": sorted(item.rule_fields)} for rid, item in view.records.items()}
        return _digest({"version": view.version, "records": canonical,
                        "rules": [item["event_id"] for item in view.active_rules],
                        "candidates": [item["event_id"] for item in view.candidates]})
