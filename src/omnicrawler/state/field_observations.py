"""Bounded read-only evidence for a reappearing field in an observation-only feed."""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import Any

from ..core.utils import json_text
from ..quality.semantic_changes import stored_record_identity

_HISTORY_LIMIT = 8
_MAX_PAGE_BYTES = 2 * 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{64}")

# Keep short/compact clocks and exact offsets (including seconds). Only seconds
# take a fraction: fromisoformat("...T00:02.5Z") otherwise adds half a second,
# not half a minute. Do not normalize +00:60 or truncate a nonzero digit.
_CLOCK_PART = r"[0-9]{2}(?::?[0-5][0-9](?::?[0-5][0-9](?:[.,][0-9]{1,6}0*)?)?)?"
_FIELD_CLOCK = re.compile(r"[0-9W-]{7,10}[Tt ]" + _CLOCK_PART + rf"(?P<zone>Z|[+-]{_CLOCK_PART})")


def field_instant(value: object) -> datetime:
    """Parse a field clock without inferring local time or losing precision."""
    if not isinstance(value, str) or len(value) > 48:
        raise ValueError
    match = _FIELD_CLOCK.fullmatch(value)
    if not match:
        raise ValueError
    stamp = datetime.fromisoformat(value)  # Validate the calendar/week date and component layout.
    offset = stamp.utcoffset()
    if offset is None or (not offset and match["zone"].startswith("-")):
        raise ValueError  # Negative zero is an unknown offset, not proof of UTC.
    return stamp.astimezone(UTC)


def observation_scope(task_key: str, setup: dict[str, Any], keys: tuple[str, ...]) -> str:
    settings = setup.get("semantic_settings", {})
    scope = setup.get("comparison_scope")
    if (task_key.startswith("id:") and isinstance(scope, str) and scope and keys
            and settings.get("coverage") == "observations" and settings.get("identity_fields") == list(keys)):
        return scope
    return ""


def stable_pair(before: dict[str, Any], after: dict[str, Any], keys: tuple[str, ...]) -> bool:
    # The general identity contract handles numeric spellings and boolean types.
    # Missing and whitespace-only keys, or ambiguous structured keys, cannot join field histories.
    return bool(keys) and all(isinstance(row.get(k), (str, int, float)) and str(row[k]).strip()
               for row in (before, after) for k in keys) and (
        stored_record_identity(before, identity_fields=keys) == stored_record_identity(after, identity_fields=keys)
    )


@dataclass(frozen=True)
class _Page:
    status: int
    digest: str
    cycle: int
    records: dict[tuple[str, str], dict[str, Any]]
    run_id: str
    response_id: int
    fetched_at: str
    fingerprint: str
    conditional: bool

    @cached_property
    def positions(self) -> dict[tuple[str, str], int]:
        return {key: index for index, key in enumerate(self.records, 1)}


class FieldHistory:
    """A batch-local cache. Never use a 304, record_versions or a checkpoint timestamp as field proof."""

    def __init__(
        self, db: sqlite3.Connection, task: str, scope: str, keys: tuple[str, ...], run: str, workspace: Path,
    ) -> None:
        self.db, self.task, self.scope, self.keys, self.run = db, task, scope, keys, run
        self.workspace = workspace.resolve()
        self._current: dict[str, tuple[str, int, str, int, str] | None] = {}
        self._pages: dict[tuple[str, str, str], _Page | None] = {}

    def _archive_matches(self, row: sqlite3.Row) -> bool:
        # Never follow an arbitrary database path, download missing bytes, or treat
        # a fresh local extraction time as an observation. Other stores stay unknown.
        from ..core.archived_source import read_archived_source

        if row["status_code"] == 304:
            return True  # A link to check against a preceding 200, not proof on its own.
        if row["status_code"] != 200:
            return False
        try:
            read_archived_source(
                self.workspace / "raw", self.workspace, dict(row), _MAX_PAGE_BYTES,
                label="字段", suffixes={".json", ".xml", ".html", ".htm", ".xhtml", ".txt"},
            )
        except (OSError, TypeError, ValueError, RuntimeError):
            return False
        return True

    def _page(self, run: str, url: str, fingerprint: str) -> _Page | None:
        if (run, url, fingerprint) not in self._pages:
            if len(self._pages) >= _HISTORY_LIMIT + 2:
                self._pages.pop(next(iter(self._pages)))
            self._pages[run, url, fingerprint] = self._verified_page(run, url, fingerprint)
        return self._pages[run, url, fingerprint]

    def _verified_page(self, run: str, url: str, fingerprint: str) -> _Page | None:
        rows = self.db.execute(
            "SELECT r.*,c.payload_json AS observation,s.payload_json AS setup,u.rowid AS cycle FROM responses r "
            "JOIN runs u ON u.run_id=r.run_id AND u.status='succeeded' "
            "JOIN run_identities i ON i.run_id=r.run_id AND i.task_key=? "
            "JOIN stage_checkpoints c ON c.run_id=r.run_id AND c.stage='record_observation' "
            "AND c.idempotency_key=r.request_fingerprint AND c.status='succeeded' "
            "JOIN stage_checkpoints s ON s.run_id=r.run_id AND s.stage='setup' AND s.idempotency_key='setup' "
            "AND s.status='succeeded' WHERE r.run_id=? AND r.request_fingerprint=? AND r.final_url=? "
            "AND r.id BETWEEN (SELECT min(id) FROM responses WHERE run_id=?2) "
            "AND (SELECT max(id) FROM responses WHERE run_id=?2) "
            "AND length(CAST(c.payload_json AS BLOB))<=? ORDER BY r.id DESC LIMIT 2",
            (self.task, run, fingerprint, url, _MAX_PAGE_BYTES),
        ).fetchall()
        if len(rows) != 1 or not self._archive_matches(rows[0]):
            return None
        receipt = rows[0]
        status, digest = receipt["status_code"], receipt["content_sha256"]
        raw, setup, cycle = receipt["observation"], receipt["setup"], receipt["cycle"]
        if status not in (200, 304) or not isinstance(digest, str) or not _SHA.fullmatch(digest):
            return None
        try:
            data = json.loads(raw)
            config = json.loads(setup)
            if (observation_scope(self.task, config, self.keys) != self.scope
                    or data.get("content_sha256") != digest or data.get("final_url") != url):
                return None
            page = {}
            for row in data["records"]:
                fields = row["data"]
                key = row["record_type"], stored_record_identity(fields, identity_fields=self.keys)
                if row["source_url"] != url or key in page:
                    return None
                page[key] = fields
            conditional = config["semantic_settings"].get("use_conditional_requests") is True
            return _Page(status, digest, cycle, page, run, receipt["id"], receipt["fetched_at"], fingerprint, conditional)
        except (AttributeError, TypeError, KeyError, ValueError):
            return None

    def clock_pages(self, before_run: str, url: str, *, run_window: tuple[str, ...] = ()) -> list[_Page]:
        """Recent receipts for one representation, newest first. Never cross the requested end run."""
        from ..services.delivery_views import load_unique_json

        endpoint = self.db.execute(
            "SELECT id,request_fingerprint,url FROM responses WHERE run_id=?1 AND final_url=?2 "
            "AND id BETWEEN (SELECT min(id) FROM responses WHERE run_id=?1) "
            "AND (SELECT max(id) FROM responses WHERE run_id=?1) LIMIT 2", (self.run, url),
        ).fetchall()
        if len(endpoint) != 1:
            return []
        last_id, fingerprint, requested_url = endpoint[0]
        if not isinstance(fingerprint, str) or not _SHA.fullmatch(fingerprint):
            return []
        limit = len(run_window) or _HISTORY_LIMIT
        if run_window:
            if limit > _HISTORY_LIMIT or run_window[0] != before_run or run_window[-1] != self.run:
                return []
            # Check ONLY identifiers first; corrupted ordering must never open a neighbouring run's archive.
            ordered = self.db.execute(
                "SELECT run_id FROM responses WHERE final_url=? AND id<=? ORDER BY id DESC LIMIT ?",
                (url, last_id, limit),
            )
            if tuple(r[0] for r in ordered) != run_window[::-1]:
                return []
        rows = self.db.execute(
            "SELECT r.id,r.run_id,r.request_fingerprint,r.etag,r.last_modified,u.started_at,u.finished_at,"
            "r.url,f.payload_json FROM responses r LEFT JOIN runs u ON u.run_id=r.run_id "
            "LEFT JOIN stage_checkpoints f ON f.run_id=r.run_id AND f.stage='fetch' "
            "AND f.idempotency_key=r.request_fingerprint AND f.status='succeeded' "
            "WHERE r.final_url=? AND r.id<=? ORDER BY r.id DESC LIMIT ?", (url, last_id, limit),
        )
        pages: list[_Page] = []
        later_time = None
        later_validator = None
        for response_id, run, fp, etag, modified, start, finish, original, payload in rows:
            if fp != fingerprint or original != requested_url:
                break
            page = self._page(run, url, fingerprint)
            if page is None or page.response_id != response_id or pages and page.cycle >= pages[-1].cycle:
                break
            try:
                fetched = load_unique_json(payload)
                if (not isinstance(fetched, dict) or fetched.get("status") != page.status
                        or fetched.get("url") != url or page.status == 304 and not page.conditional):
                    break
                values = (start, page.fetched_at, finish)
                begin, at, end = (field_instant(value) for value in values)
                if not begin <= at <= end or later_time is not None and at > later_time:
                    break
            except (ValueError, TypeError, OverflowError, RecursionError):
                break
            validator = (etag, modified)
            if pages and pages[-1].status == 304 and (
                not any(validator) or validator != later_validator or page.digest != pages[-1].digest
            ):
                break
            pages.append(page)
            later_time, later_validator = at, validator
        while pages and pages[-1].status == 304:
            pages.pop()  # A conditional receipt with no verified 200 is not evidence of any field.
        if not any(page.run_id == before_run for page in pages):
            return []
        return pages

    def _field_traces(
        self, page: _Page, url: str, kind: str, identity: str, row: dict[str, Any],
        *, direct_rules: dict[str, Any] | None = None,
    ) -> set[str]:
        """Read the original extraction trace by primary key; never attribute derived columns to the source."""
        from ..core.models import CrawlRequest, ExtractedRecord
        from ..core.record_storage_identity import storage_identity
        from ..services.delivery_views import load_unique_json

        request = CrawlRequest(url, _fingerprint_pin=page.fingerprint)
        record = ExtractedRecord(url, kind, row)
        position = page.positions[kind, identity]
        # Ordinary positional writes and writes deduplicated by the same business
        # key are reproducible from the receipt. Other storage identities stay unknown.
        ids = [storage_identity(page.run_id, request, record, position, keys)[0] for keys in ((), self.keys)]
        traces = self.db.execute(
            "SELECT run_id,request_fingerprint,source_url,record_type,data_json,evidence_json FROM records "
            "WHERE record_id IN (?,?) AND length(CAST(evidence_json AS BLOB))<=?", (*ids, _MAX_PAGE_BYTES),
        ).fetchall()
        if len(traces) != 1 or traces[0][:5] != (page.run_id, page.fingerprint, url, kind, json_text(row)):
            return set()
        try:
            proof = load_unique_json(traces[0][5])
        except (TypeError, ValueError, RecursionError):
            return set()
        if not isinstance(proof, dict):
            return set()
        if direct_rules is not None:
            if type(proof.get("item")) is not int or proof["item"] != position:
                return set()
            for name, rule in direct_rules.items():
                entry = proof.get(name)
                if (not isinstance(entry, dict) or entry.get("path") != name or entry.get("source_url") != url
                        or entry.get("conflicts") or json_text(entry.get("rule")) != json_text(rule)
                        or type(entry.get("matches")) is not int or entry["matches"] != int(name in row)
                        or any(k not in entry or json_text(entry[k]) != json_text(row.get(name))
                               for k in ("raw_value", "clean_value"))):
                    return set()
        supported = set()
        for name, value in row.items():
            item = proof.get(name)
            if (isinstance(item, dict) and item.get("source_url") == url and not item.get("conflicts")
                    and type(item.get("matches")) is int and item["matches"] == 1
                    and "clean_value" in item and json_text(item["clean_value"]) == json_text(value)):
                supported.add(name)
        return supported

    def field_times(
        self, pages: list[_Page], before_run: str, url: str, kind: str, identity: str,
        before: dict[str, Any], after: dict[str, Any], ignored: set[str],
        *, direct_rules: dict[str, Any] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Bind a check to the exact row observed in its 200. No values or source URLs leave this view."""
        fields: dict[str, dict[str, Any]] = {}
        observed = None
        supported: set[str] = set()
        for page in reversed(pages):
            row = page.records.get((kind, identity))
            if row is None:
                return {}
            actual = json_text(row)
            if (page.run_id == before_run and actual != json_text(before)
                    or page.run_id == self.run and actual != json_text(after)):
                return {}
            if page.status == 200:
                entity = self.db.execute(
                    "SELECT data_json FROM entity_observations WHERE run_id=? AND source_url=? AND record_type=? "
                    "AND identity=? AND task_key=? AND comparison_scope=?",
                    (page.run_id, url, kind, identity, self.task, self.scope),
                ).fetchone()
                if entity is None or entity[0] != actual:
                    return {}
                supported = self._field_traces(page, url, kind, identity, row, direct_rules=direct_rules)
                if not supported.issuperset(self.keys):
                    return {}
                observed = actual
            elif observed != actual:
                return {}
            for name in row:
                if name.casefold() in ignored:
                    continue
                if name not in supported:
                    fields.pop(name, None)
                    continue
                if page.status == 200:
                    fields[name] = {
                        "presence": "absent" if name not in after else "null" if after[name] is None else "value",
                        "last_observed_200_at": page.fetched_at, "observed_run_id": page.run_id,
                        "last_checked_304_at": None, "checked_run_id": None,
                    }
                else:
                    fields[name].update(last_checked_304_at=page.fetched_at, checked_run_id=page.run_id)
        return fields

    def earlier(
        self, before_run: str, url: str, kind: str, identity: str, before: dict[str, Any], wanted: tuple[str, ...],
        *, pending_run: str | None = None, completed_row: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One bounded entity-index walk for all missing baseline columns; stop at ambiguous evidence."""
        if not wanted:
            return {}
        # Neither a second representation at the same URL nor a 304 proves this observation.
        if url not in self._current:
            current = self.db.execute(
                "SELECT r.*,u.rowid AS cycle,u.status AS run_status FROM responses r "
                "JOIN runs u ON u.run_id=r.run_id WHERE r.run_id=?1 AND r.final_url=?2 "
                "AND r.id BETWEEN (SELECT min(id) FROM responses WHERE run_id=?1) "
                "AND (SELECT max(id) FROM responses WHERE run_id=?1) LIMIT 2", (self.run, url),
            ).fetchall()
            self._current[url] = None
            if len(current) == 1 and (completed_row is not None or self._archive_matches(current[0])):
                row = current[0]
                self._current[url] = (row["request_fingerprint"], row["status_code"], row["content_sha256"],
                                      row["cycle"], row["run_status"])
        response = self._current[url]
        if response is None:
            return {}
        fingerprint, status, digest, cycle, run_status = response
        if (not isinstance(fingerprint, str) or not _SHA.fullmatch(fingerprint)
                or not isinstance(digest, str) or not _SHA.fullmatch(digest)):
            return {}
        if completed_row is not None:
            # Review reads the closed receipt. Live ingress runs before writing that checkpoint.
            current_page = self._page(self.run, url, fingerprint)
            if current_page is None or json_text(current_page.records.get((kind, identity))) != json_text(completed_row):
                return {}
        elif run_status != "running":
            return {}
        if pending_run is not None:
            # A repeated candidate may count toward notification confirmations.
            # Its field evidence is still the original 200, never today's 304.
            candidate = self._page(pending_run, url, fingerprint)
            if (candidate is None or candidate.status != 200 or candidate.cycle >= cycle
                    or status not in (200, 304) or status == 304 and digest != candidate.digest
                    or json_text(candidate.records.get((kind, identity))) != json_text(before)):
                return {}
            cycle = candidate.cycle
        elif status != 200:
            return {}
        anchor = self._page(before_run, url, fingerprint)
        if anchor is None or anchor.cycle >= cycle or (kind, identity) not in anchor.records:
            return {}
        prior = anchor.records[kind, identity]
        if pending_run is None and json_text(prior) != json_text(before):
            return {}
        if pending_run is not None:
            wanted = tuple(name for name in wanted if name not in prior)
            if not wanted:
                return {}
        rows = self.db.execute(
            "SELECT e.run_id,e.source_url,e.data_json FROM entity_observations e "
            "WHERE e.task_key=? AND e.comparison_scope=? "
            "AND e.record_type=? AND e.identity=? AND e.id<("
            "SELECT id FROM entity_observations WHERE run_id=? AND source_url=? AND record_type=? AND identity=?) "
            "ORDER BY e.id DESC LIMIT ?",
            (self.task, self.scope, kind, identity, before_run, url, kind, identity, _HISTORY_LIMIT),
        )
        result: dict[str, Any] = {}
        last_cycle = anchor.cycle
        conditional = anchor if anchor.status == 304 else None
        for run, old_url, raw in rows:
            if old_url != url:
                break
            page = self._page(run, url, fingerprint)
            if page is None or page.cycle >= last_cycle or (kind, identity) not in page.records:
                break
            fields = page.records[kind, identity]
            if json_text(fields) != raw or not stable_pair(fields, before, self.keys):
                break
            if conditional and (page.digest != conditional.digest
                                or json_text(conditional.records.get((kind, identity))) != raw):
                break
            last_cycle = page.cycle
            conditional = page if page.status == 304 else None
            if conditional:
                continue
            for name in wanted:
                if name in fields:
                    result.setdefault(name, fields[name])
            if len(result) == len(wanted):
                break
        return result
