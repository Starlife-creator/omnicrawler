"""Replay explicit event/lot stage labels from a bounded window of archived observations."""
from __future__ import annotations

import re
import sqlite3
from typing import Any

from ..core.archived_source import read_archived_source
from ..core.config import AppConfig
from ..core.models import CrawlRequest
from ..pipeline._run import _comparison_scope
from ..state.field_observations import FieldHistory, _Page
from ..state.state_store_discovery import run_end_coverage
from ..templates.capture import config_digest
from .column_preview import (
    _checkpoint,
    _column_snapshot,
    _digest,
    _projection,
    _protect_aliases,
    _validate_path,
)
from .delivery_bundle import _run_receipt
from .delivery_views import load_unique_json
from .release_history import replay_release_history

_PROFILE = "source_stage_v1"
# Source labels, not a workflow: do not infer approval from scheduling, or actual service from either.
_LABELS = {
    "proposed": "提议", "discussed": "讨论", "approved": "获批",
    "scheduled": "排班", "postponed": "延期", "withdrawn": "撤回",
}
_STAGES = {label: stage for stage, alias in _LABELS.items() for label in (stage, alias)}


class _ReviewError(ValueError):
    """Only known reasons are returned, not database errors, source values or URLs."""


def _contract(config: AppConfig, field: str) -> tuple[str, tuple[str, ...]]:
    task = config.section("project").get("task_id")
    updates, extract = config.section("updates"), config.section("extract")
    keys = tuple(updates.get("identity_fields", []))
    fields = extract.get("fields", {})
    if (not isinstance(task, str) or not task.strip() or not updates.get("enabled")
            or updates.get("coverage") != "observations" or len(keys) != 2 or len(set((*keys, field))) != 3
            or extract.get("json_columnar") or extract.get("mode") != "json" or extract.get("item_path") not in ("$[*]", "$.items[*]")):
        raise _ReviewError("requires_event_and_scope_observations")
    for name in (*keys, field):
        rule = fields.get(name)
        if (name == "item" or name.startswith("_") or not re.fullmatch(r"[\w-]{1,128}", name)
                or not isinstance(rule, dict) or set(rule) - {"path", "preserve_null"} or rule.get("path") != name
                or name.casefold() in {key.casefold() for key in updates.get("ignored_fields", [])}):
            raise _ReviewError("requires_direct_fields")
        _validate_path(name)
        _protect_aliases(config, fields, name)
    return "id:" + task, keys


def _window(
    db: sqlite3.Connection, config: AppConfig, task: str, before: str, after: str, scope: str,
) -> tuple[list[str], str]:
    source = config.section("source")
    files = source.get("local_files")
    if (source.get("kind") != "file" or source.get("seeds") or source.get("local_root") is not None
            or not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], str)
            or not re.fullmatch(r"[\w-][\w .-]{0,155}\.json", files[0], re.I)):
        raise _ReviewError("requires_one_local_json_file")
    # Construct the local request from the original declaration, without opening or resolving today's input.
    request = CrawlRequest((config.path.parent / files[0]).as_uri())
    runs = db.execute(
        "SELECT r.run_id,r.status,r.summary_json FROM runs r JOIN run_identities i ON i.run_id=r.run_id "
        "WHERE i.task_key=? AND r.rowid BETWEEN (SELECT rowid FROM runs WHERE run_id=?) AND "
        "(SELECT rowid FROM runs WHERE run_id=?) ORDER BY r.rowid LIMIT 9", (task, before, after),
    ).fetchall()
    ids = [r["run_id"] for r in runs]
    if not 2 <= len(ids) <= 8 or ids[0] != before or ids[-1] != after:
        raise _ReviewError("invalid_event_window")
    expected = config_digest(config)
    for run, status, summary in runs:
        if status != "succeeded" or _run_receipt(status, run, summary)["coverage"] == "partial":
            raise _ReviewError("incomplete_run")
        receipt = load_unique_json(summary)
        coverage = run_end_coverage(receipt, run)
        if (receipt.get("run_id") != run or receipt.get("status") != status
                or any(type(receipt.get(k)) is not int or receipt[k] != v
                       for k, v in (("processed", 1), ("responses", 1), ("errors", 0)))
                or coverage["observed_traversal"] != "observed_paths_exhausted"
                or any(coverage.get(k) != 0 for k in ("workspace_unfinished_requests", "known_discovery_gaps",
                                                     "failed_discovery_steps", "unrecorded_discovery_steps"))):
            raise _ReviewError("incomplete_run")
        setup = _checkpoint(db, run, "setup", "setup")
        if setup.get("config_sha256") != expected or setup.get("comparison_scope") != scope:
            raise _ReviewError("changed_configuration")
        sources = db.execute(
            "SELECT url,final_url,request_fingerprint,status_code,content_type,content_sha256 FROM responses "
            "WHERE run_id=? LIMIT 2", (run,),
        ).fetchall()
        if len(sources) != 1 or sources[0][:5] != (request.url, request.url, request.fingerprint, 200, "application/json"):
            raise _ReviewError("source_binding_mismatch")
        # Reject ambiguous observation keys (even nested ones) before opening any archive.
        observations = db.execute(
            "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' "
            "AND idempotency_key=? AND status='succeeded' AND length(CAST(payload_json AS BLOB))<=? LIMIT 2",
            (run, request.fingerprint, 2 * 1024 * 1024),
        ).fetchall()
        if len(observations) != 1:
            raise _ReviewError("unverified_observation")
        observed = load_unique_json(observations[0][0])
        if (observed.get("final_url") != request.url or observed.get("content_sha256") != sources[0][5]
                or not isinstance(observed.get("records"), list) or len(observed["records"]) > 256):
            raise _ReviewError("unverified_observation")
    return ids, request.url


def _documents(
    db: sqlite3.Connection, config: AppConfig, page: _Page,
) -> list[dict[str, Any]]:
    receipt = db.execute("SELECT * FROM responses WHERE id=? AND run_id=?", (page.response_id, page.run_id)).fetchone()
    workspace = config.workspace.resolve()
    if receipt is None or receipt["content_type"] != "application/json":
        raise _ReviewError("requires_json_source")
    source, _ = read_archived_source(workspace / "raw", workspace, dict(receipt), 2 * 1024 * 1024,
                                     label="JSON", suffixes={".json"})
    obj = load_unique_json(source.body)
    rows = obj.get("items") if config.section("extract")["item_path"] == "$.items[*]" else obj
    if not isinstance(rows, list) or len(rows) != len(page.records) or not all(isinstance(x, dict) for x in rows):
        raise _ReviewError("incomplete_observations")
    return rows


def _read_history(
    db: sqlite3.Connection, config: AppConfig, before: str, after: str, field: str,
) -> dict[str, Any]:
    task, keys = _contract(config, field)
    scope = _comparison_scope(config)
    ids, url = _window(db, config, task, before, after, scope)
    history = FieldHistory(db, task, scope, keys, after, config.workspace)
    direct = {name: config.section("extract")["fields"][name] for name in (*keys, field)}
    pages = list(reversed(history.clock_pages(before, url, run_window=tuple(ids))))
    if [p.run_id for p in pages] != ids or any(p.status != 200 for p in pages):
        raise _ReviewError("requires_consecutive_archive_receipts")
    identities = {identity for page in pages for kind, identity in page.records}
    if not 1 <= len(identities) <= 256:
        raise _ReviewError("unsupported_scope_count")
    tracks: dict[str, list[dict[str, Any]]] = {key: [] for key in sorted(identities)}
    signatures: dict[str, str] = {}
    sources = []
    for page in pages:
        raw = _documents(db, config, page)
        sources.append({"run_id": page.run_id, "observed_at": page.fetched_at, "content_sha256": page.digest,
                        "request_fingerprint": page.fingerprint})
        if any(kind != "json_item" for kind, _ in page.records):
            raise _ReviewError("requires_json_items")
        for key, track in tracks.items():
            state, stage, position = "not_observed", None, None
            kind = "json_item"
            row = page.records.get((kind, key))
            if row is not None:
                position = page.positions[kind, key]
                signature = _projection(row, keys)
                if (signatures.setdefault(key, signature) != signature
                        or any(type(row.get(k)) not in (str, int) or not str(row[k]).strip() for k in keys)
                        or _projection(raw[position - 1], (*keys, field)) != _projection(row, (*keys, field))):
                    raise _ReviewError("source_binding_mismatch")
                proof = history.field_times([page], page.run_id, url, kind, key, row, row, set(), direct_rules=direct)
                if not set(keys).issubset(proof) or field in row and field not in proof:
                    raise _ReviewError("unverified_extraction")
                value = row.get(field)
                stage = _STAGES.get(value) if isinstance(value, str) else None
                state = ("missing_field" if field not in row else "null" if value is None
                         else "unmapped" if stage is None else "observed")
            previous = track[-1] if track else {}
            version = supersedes = None
            if stage is not None:
                if previous.get("stage") == stage:
                    version = previous["version"]
                else:
                    version = _digest([_PROFILE, task, scope, field, key, page.run_id, page.digest, stage])
                    supersedes = previous.get("version")
            track.append({"run_id": page.run_id, "position": position, "state": state, "stage": stage,
                          "version": version, "supersedes": supersedes})
    return {
        "status": "event_history", "identity_fields": list(keys), "stage_field": field,
        "item_path": config.section("extract")["item_path"], "version_scope": "contiguous_window",
        "sources": sources, "tracks": [
            {"identity": key, "history": items, "current_stage": items[-1]["stage"],
             "actual_performance": "not_established"}
            for key, items in tracks.items()
        ],
    }


def replay_event_history(config: AppConfig, before: str, after: str, field: str) -> dict[str, Any]:
    """Return the bounded, read-only history or no claims at all; never enqueue, notify or write facts."""
    result: dict[str, Any] = {"profile": _PROFILE, "status": "needs_review", "tracks": [], "sources": [],
                              "network_requests": 0, "notifications_sent": 0, "applied": False}
    try:
        with _column_snapshot(config) as db:
            replay = _read_history(db, config, before, after, field)
        result.update(replay)
    except _ReviewError as exc:
        result["reason"] = str(exc)
    except (OSError, sqlite3.Error, TypeError, ValueError, LookupError, AttributeError, RuntimeError, OverflowError):
        result["reason"] = "unverified_event_history"
    return result


__all__ = ["replay_event_history", "replay_release_history"]
