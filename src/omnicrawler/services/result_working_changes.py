"""Resumable invalidations from one run's committed working records, not a delivery."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

_MAX_CHANGES = 256
_MAX_SQLITE_INT = (1 << 63) - 1


@dataclass(frozen=True, slots=True)
class WorkingCursor:
    run_id: str
    stream_id: str
    sequence: int = 0


@dataclass(frozen=True, slots=True)
class WorkingChange:
    sequence: int
    record_id: str
    action: str


@dataclass(frozen=True, slots=True)
class WorkingChanges:
    cursor: WorkingCursor
    run_status: str
    head: int
    changes: tuple[WorkingChange, ...]
    more: bool


def read_working_changes(
    db_path: Path, run_id: str, *, cursor: WorkingCursor | None = None, limit: int = 100,
) -> WorkingChanges:
    """Read IDs only. An upsert invalidates the working row; it isn't a stored historic payload.

    Each poll sees one SQLite snapshot, does not pin a reader between polls, and
    returns an indexed bounded page. No filesystem export or old run is consulted.
    """
    if type(limit) is not int or not 1 <= limit <= _MAX_CHANGES:
        raise ValueError("working-record limit must be between 1 and 256")
    if not isinstance(run_id, str) or not 1 <= len(run_id) <= 80:
        raise ValueError("working records require one explicit run ID")
    if cursor is not None and (
        cursor.run_id != run_id or type(cursor.sequence) is not int or not 0 <= cursor.sequence <= _MAX_SQLITE_INT
    ):
        raise ValueError("cursor does not belong to this working run")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as con:
        con.execute("BEGIN")
        if not con.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='working_record_streams'"
        ).fetchone():
            raise ValueError("working stream is unavailable for this state database")
        row = con.execute(
            "SELECT s.stream_id,r.status FROM working_record_streams s JOIN runs r USING(run_id) WHERE s.run_id=?",
            (run_id,),
        ).fetchone()
        if row is None:
            raise ValueError("run has no working stream; use its verified delivery if available")
        stream_id, status = row
        sequence = 0 if cursor is None else cursor.sequence
        if cursor is not None and cursor.stream_id != stream_id:
            raise ValueError("working stream changed; discard the cached view")
        if sequence and not con.execute(
            "SELECT 1 FROM working_record_changes WHERE run_id=? AND seq=?", (run_id, sequence),
        ).fetchone():
            raise ValueError("working cursor is no longer available; discard the cached view")
        tail = con.execute(
            "SELECT seq FROM working_record_changes WHERE run_id=? ORDER BY seq DESC LIMIT 1", (run_id,),
        ).fetchone()
        head = tail[0] if tail is not None else 0
        rows = con.execute(
            "SELECT seq,record_id,action FROM working_record_changes WHERE run_id=? AND seq>? "
            "ORDER BY seq LIMIT ?", (run_id, sequence, limit + 1),
        ).fetchall()
        changes = tuple(WorkingChange(*record) for record in rows[:limit])
        next_sequence = changes[-1].sequence if changes else sequence
        return WorkingChanges(WorkingCursor(run_id, stream_id, next_sequence), status, head, changes, len(rows) > limit)


@dataclass(frozen=True, slots=True)
class WorkingPreview:
    run_status: str
    head: int
    rows: tuple[tuple[str, str, str | None], ...]


def read_working_preview(db_path: Path, run_id: str) -> WorkingPreview:
    """Recent visible mutations, at most 64 result rows and 2 KiB per row."""
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as con:
        con.execute("BEGIN")
        current = con.execute(
            "SELECT r.status FROM runs r JOIN working_record_streams s USING(run_id) WHERE r.run_id=?",
            (run_id,),
        ).fetchone()
        if current is None:
            raise ValueError("run has no working stream")
        seq = con.execute(
            "SELECT seq FROM working_record_changes WHERE run_id=? ORDER BY seq DESC LIMIT 1", (run_id,),
        ).fetchone()
        rows = con.execute(
            """
            WITH recent AS (
                SELECT record_id, seq FROM working_record_changes WHERE run_id=? ORDER BY seq DESC LIMIT 64
            ), dedup AS (
                SELECT record_id, max(seq) AS last_seq FROM recent GROUP BY record_id
            )
            SELECT r.record_id, r.record_type,
                CASE WHEN length(CAST(r.data_json AS BLOB)) <= 2048 THEN r.data_json END
            FROM dedup JOIN records r ON r.record_id=dedup.record_id AND r.run_id=?
            ORDER BY dedup.last_seq DESC
            """,
            (run_id, run_id),
        ).fetchall()
        return WorkingPreview(current[0], seq[0] if seq else 0, tuple(rows))
