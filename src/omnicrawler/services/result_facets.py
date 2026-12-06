"""Bounded, offline quality facets over one run of a read-only state database."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from types import MappingProxyType

from ..quality.output_metrics import record_quality_counts

STATUSES = ("valid", "review", "unassessed")
DEFAULT_MAX_RECORDS = 10_000
DEFAULT_MAX_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class FacetRecord:
    record_id: str
    source_url: str
    record_type: str
    data_json: str
    evidence_json: str
    status: str


@dataclass(frozen=True, slots=True)
class QualitySnapshot:
    run_id: str | None
    reason: str | None
    counts: Mapping[str, int] | None
    _rows: tuple[FacetRecord, ...] = ()

    def select(
        self, status: str | None = None, *, query: str = "", offset: int = 0, limit: int = 100,
    ) -> tuple[FacetRecord, ...]:
        """Literal case-insensitive substring, in insertion order, from this snapshot only."""
        if self.reason is not None:
            raise ValueError(f"facet not computed: {self.reason}")
        if status is not None and status not in STATUSES:
            raise ValueError("unknown quality status")
        if offset < 0 or limit < 0:
            raise ValueError("offset and limit must be non-negative")
        needle = query.casefold()

        def matches(row: FacetRecord) -> bool:
            return (status is None or row.status == status) and (
                not needle or any(needle in s.casefold() for s in (
                    row.record_id, row.source_url, row.record_type, row.data_json,
                ))
            )

        return tuple(islice(filter(matches, self._rows), offset, offset + limit))


def classify_record_quality(raw: str) -> str:
    """Classify a persisted record by the same quality vocabulary as facets."""
    try:
        evidence = json.loads(raw)
    except (ValueError, RecursionError):
        return "unassessed"
    quality = evidence.get("_quality") if isinstance(evidence, dict) else None
    if isinstance(quality, dict) and quality.get("assessment") == "unassessed":
        return "unassessed"
    # Reuse the persisted-contract metric, including invalid, duplicate and anomaly flags.
    counts = record_quality_counts((evidence,))
    return next(status for status in STATUSES if counts[status])


def load_quality_snapshot(
    db_path: str | Path, run_id: str | None = None, *,
    max_records: int = DEFAULT_MAX_RECORDS, max_bytes: int = DEFAULT_MAX_BYTES,
    cancelled: Callable[[], bool] | None = None,
) -> QualitySnapshot:
    """Read a bounded run, or report why *no* whole-run result was computed.

    None selects the most recently started run (even if empty). Budget covers the
    combined bytes of the five persisted text columns, not Python's object overhead.
    Missing files, unreadable DBs and schema errors are errors, never empty results.
    A record without an ID makes the full snapshot unavailable (``invalid_data``).
    """
    if max_records < 0 or max_bytes < 0:
        raise ValueError("budgets must be non-negative")

    def unavailable(reason: str) -> QualitySnapshot:
        return QualitySnapshot(run_id, reason, None)

    if cancelled and cancelled():
        return unavailable("cancelled")
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as con:
        if cancelled is not None:
            con.set_progress_handler(cancelled, 1000)
        try:
            con.execute("BEGIN")
            if run_id is None:
                latest = con.execute(
                    "SELECT run_id FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1",
                ).fetchone()
                if latest is None:
                    return unavailable("no_run")
                run_id = latest[0]
            elif not con.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone():
                return unavailable("no_run")

            if con.execute(
                "SELECT 1 FROM records WHERE run_id=? LIMIT 1 OFFSET ?", (run_id, max_records),
            ).fetchone():
                return unavailable("row_budget")

            # Probe sizes *before* transferring any large payload to Python. The
            # explicit transaction keeps these checks and the result rows consistent.
            used = 0
            size_rows = con.execute(
                "SELECT length(CAST(record_id AS BLOB))+length(CAST(source_url AS BLOB))"
                "+length(CAST(record_type AS BLOB))+length(CAST(data_json AS BLOB))"
                "+length(CAST(evidence_json AS BLOB)) FROM records WHERE run_id=?", (run_id,),
            )
            for (size,) in size_rows:
                # SQLite permits NULL in the rowid table's TEXT PRIMARY KEY.
                # The size sum propagates NULL; reject instead of skipping a row
                # or exposing an unidentifiable record in the snapshot.
                if size is None:
                    return unavailable("invalid_data")
                used += size
                if used > max_bytes:
                    return unavailable("byte_budget")
                if cancelled and cancelled():
                    return unavailable("cancelled")
            counts = dict.fromkeys(STATUSES, 0)
            rows: list[FacetRecord] = []
            cursor = con.execute(
                "SELECT record_id,source_url,record_type,data_json,evidence_json "
                "FROM records WHERE run_id=? ORDER BY rowid", (run_id,),
            )
            for record_id, url, kind, data, evidence in cursor:
                if cancelled and cancelled():
                    return unavailable("cancelled")
                status = classify_record_quality(evidence)
                counts[status] += 1
                rows.append(FacetRecord(record_id, url, kind, data, evidence, status))
            return QualitySnapshot(run_id, None, MappingProxyType(counts), tuple(rows))
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT and cancelled is not None:
                return unavailable("cancelled")
            raise
