"""Bounded read-only evidence for a reappearing field in an observation-only feed."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, NamedTuple

from ..core.utils import json_text
from ..quality.semantic_changes import stored_record_identity

_HISTORY_LIMIT = 8
_MAX_PAGE_BYTES = 2 * 1024 * 1024
_SHA = re.compile(r"[0-9a-f]{64}")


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


class _Page(NamedTuple):
    status: int
    digest: str
    cycle: int
    records: dict[tuple[str, str], dict[str, Any]]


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
        from ..services.page_markdown_delivery import read_archived_source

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
        row = rows[0]
        status, digest = row["status_code"], row["content_sha256"]
        raw, setup, cycle = row["observation"], row["setup"], row["cycle"]
        if status not in (200, 304) or not isinstance(digest, str) or not _SHA.fullmatch(digest):
            return None
        try:
            data = json.loads(raw)
            if (observation_scope(self.task, json.loads(setup), self.keys) != self.scope
                    or data.get("content_sha256") != digest or data.get("final_url") != url):
                return None
            page = {}
            for row in data["records"]:
                fields = row["data"]
                key = row["record_type"], stored_record_identity(fields, identity_fields=self.keys)
                if row["source_url"] != url or key in page:
                    return None
                page[key] = fields
            return _Page(status, digest, cycle, page)
        except (AttributeError, TypeError, KeyError, ValueError):
            return None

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
