"""Local synthetic state only; no sockets, GUI, or crawl required."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.services.result_facets import load_quality_snapshot
from omnicrawler.state.schema import SCHEMA


def _quality(**changes: object) -> str:
    quality = {"review_required": False, "missing_required": [], "validation_errors": [], **changes}
    return json.dumps({"_quality": quality})


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "state #1.sqlite"
    with closing(sqlite3.connect(path)) as con, con:
        con.executescript(SCHEMA)
        con.executemany(
            "INSERT INTO runs(run_id,project_name,config_path,started_at,status) VALUES(?,'p','x',?,'ok')",
            [("old", "2020-01-01"), ("new", "2020-02-01")],
        )
    return path


def _insert(con: sqlite3.Connection, run: str, name: str | None, raw: str, *, data: str = "{}") -> None:
    con.execute(
        "INSERT INTO records VALUES(?, ?, 'fp', 'local:fixture', 'demo', ?, ?, 'now')",
        (name, run, data, raw),
    )


def test_whole_run_counts_drilldown_and_literal_query(db: Path) -> None:
    with closing(sqlite3.connect(db)) as con, con:
        _insert(con, "old", "wrong-run", _quality(review_required=True))
        for i in range(1001):
            _insert(con, "new", str(i), _quality())
        for idx, evidence in enumerate((
            _quality(validation_errors=["invalid"]),
            _quality(missing_required=["title"]),
            _quality(duplicate=True),
            _quality(anomalies=["unexpected"]),
            _quality(review_required=True),
        )):
            _insert(con, "new", f"review-{idx}", evidence, data='{"title":"Straße (100%_)"}')
        for idx, evidence in enumerate((
            "{", "null", "[]", "{}", '{"_quality":false}', _quality(review_required=1),
            _quality(missing_required=None), _quality(assessment="unassessed", review_required=True),
        )):
            _insert(con, "new", f"unknown-{idx}", evidence)

    snap = load_quality_snapshot(db)
    assert snap.run_id == "new" and snap.reason is None
    assert snap.counts == {"valid": 1001, "review": 5, "unassessed": 8}
    for status, expected in snap.counts.items():
        rows = snap.select(status, limit=2000)
        assert len(rows) == expected
        assert all(row.status == status and row.record_id != "wrong-run" for row in rows)
    assert [r.record_id for r in snap.select("review", query="STRASSE (100%_)", offset=2, limit=2)] == [
        "review-2", "review-3",
    ]
    assert snap.select("valid", query="100%_") == ()
    assert snap.select(query="SELECT 1;") == ()
    assert snap.select("valid", offset=1000)[0].record_id == "1000"


def test_budget_is_not_an_empty_or_partial_result(db: Path) -> None:
    data = '{"name":"雪"}'
    evidence = _quality()
    size = sum(len(s.encode()) for s in ("id", "local:fixture", "demo", data, evidence))
    with closing(sqlite3.connect(db)) as con, con:
        _insert(con, "new", "id", evidence, data=data)
    for result, reason in [
        (load_quality_snapshot(db, max_records=0), "row_budget"),
        (load_quality_snapshot(db, max_bytes=size - 1), "byte_budget"),
        (load_quality_snapshot(db, cancelled=lambda: True), "cancelled"),
    ]:
        assert result.reason == reason
        assert result.counts is None
        with pytest.raises(ValueError, match="not computed"):
            result.select("valid")
    assert load_quality_snapshot(db, max_records=1, max_bytes=size).counts == {
        "valid": 1, "review": 0, "unassessed": 0,
    }
    assert load_quality_snapshot(db, "old", max_records=0, max_bytes=0).counts == {
        "valid": 0, "review": 0, "unassessed": 0,
    }


def test_budget_and_payload_share_snapshot_with_concurrent_writer(db: Path) -> None:
    with closing(sqlite3.connect(db)) as con, con:
        _insert(con, "new", "original", _quality(), data='{"name":"before"}')
    calls = 0

    def advance_writer() -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:  # first check precedes BEGIN, subsequent ones occur inside the transaction
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("UPDATE records SET evidence_json=? WHERE record_id='original'", (_quality(duplicate=True),))
                _insert(con, "new", "late", _quality())
        return False

    old = load_quality_snapshot(db, "new", max_records=1, cancelled=advance_writer)
    assert calls >= 2
    assert old.counts == {"valid": 1, "review": 0, "unassessed": 0}
    assert [r.record_id for r in old.select("valid")] == ["original"]
    assert old.select("review") == ()
    latest = load_quality_snapshot(db, "new")
    assert latest.counts == {"valid": 1, "review": 1, "unassessed": 0}
    assert [r.record_id for r in latest.select("review")] == ["original"]


def test_absent_run_missing_db_and_invalid_requests(db: Path, tmp_path: Path) -> None:
    missing = tmp_path / "absent.db"
    with pytest.raises(sqlite3.OperationalError):
        load_quality_snapshot(missing, "none")
    assert not missing.exists()
    missing_run = load_quality_snapshot(db, "none")
    assert missing_run.reason == "no_run" and missing_run.counts is None
    with pytest.raises(ValueError, match="budget"):
        load_quality_snapshot(db, "new", max_bytes=-1)
    empty = load_quality_snapshot(db, "new")
    with pytest.raises(ValueError, match="unknown"):
        empty.select("typo")
    with pytest.raises(ValueError, match="offset"):
        empty.select(offset=-1)
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("DELETE FROM runs")
    assert load_quality_snapshot(db).reason == "no_run"

def test_production_schema_null_id_is_invalid_data_not_a_partial_snapshot(db: Path) -> None:
    with closing(sqlite3.connect(db)) as con, con:
        _insert(con, "new", "real-id", _quality())
        # SQLite accepts NULL in this rowid table's TEXT PRIMARY KEY.
        _insert(con, "new", None, _quality())
    snapshot = load_quality_snapshot(db, "new")
    assert snapshot.run_id == "new" and snapshot.reason == "invalid_data"
    assert snapshot.counts is None
    with pytest.raises(ValueError, match="not computed: invalid_data"):
        snapshot.select()
