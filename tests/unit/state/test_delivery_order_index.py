"""Guard the work needed for an ordered delivery preview, not its wall-clock time."""
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from zipfile import ZipFile

from omnicrawler.services import delivery_bundle
from omnicrawler.services.delivery_views import DeliveryView
from omnicrawler.state.state_store import StateStore

_VIEW = DeliveryView("sample", ("id",), ("unassessed",))
_INSERT = (
    "INSERT INTO records(record_id, run_id, created_at, data_json, "
    "request_fingerprint, source_url, record_type, evidence_json) VALUES(?, ?, ?, ?, '', '', 'row', '{}')"
)


def _seed(path: Path, padding: int = 0) -> str:
    with StateStore(path) as state:
        run = state.start_run("selected", "fixture.yaml")
        other = state.start_run("other", "other.yaml")
        with state.conn:
            for owner, date, ids in [
                (run, "2026-12-03", ["0-later"]),
                (other, "2026-12-01", ["other"]),
                (run, "2026-12-02", ["b", "a"]),  # Tied timestamps, reverse insertion order.
                (run, "2026-12-04", (f"pad-{i}" for i in range(padding))),
            ]:
                state.conn.executemany(_INSERT, ((rid, owner, date, json.dumps({"id": rid})) for rid in ids))
        state.finish_run(run, "succeeded", {})
        return run


def test_first_preview_page_uses_ordered_index_without_scanning_the_run(tmp_path, monkeypatch):
    original = delivery_bundle._delivery_run
    work: list[int] = []

    @contextmanager
    def observe(database, run_id):
        # Observe the query actually executed by the public preview, after its run receipt.
        with original(database, run_id) as (conn, receipt):
            statements: list[str] = []
            steps = 0

            def step():
                nonlocal steps
                steps += 1
                return 0

            conn.set_trace_callback(statements.append)
            conn.set_progress_handler(step, 1)
            yield conn, receipt
            conn.set_progress_handler(None, 0)
            conn.set_trace_callback(None)
            (query,) = statements
            plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + query)]
            assert any("idx_records_delivery_order" in line for line in plan), plan
            assert not any("TEMP B-TREE" in line for line in plan), plan
            work.append(steps)

    monkeypatch.setattr(delivery_bundle, "_delivery_run", observe)
    for padding in (0, 4096):
        path = tmp_path / f"run-{padding}.sqlite"
        run = _seed(path, padding)
        page = delivery_bundle.preview_bundle(path, run, _VIEW, limit=2)
        assert page["rows"] == [{"id": "a"}, {"id": "b"}]
        assert page["truncation_reason"] == "limit"
    small, large = work
    assert 0 < large <= 2 * small, work  # No linear growth for the same page and lookahead.


def test_v2_delivery_stays_read_only_until_writer_adds_the_index_once(tmp_path):
    path = tmp_path / "state.sqlite"
    run = _seed(path)
    index_info = "PRAGMA index_info(idx_records_delivery_order)"
    history = "SELECT version, applied_at, backup_name FROM schema_migrations ORDER BY version"
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("DROP INDEX IF EXISTS idx_records_delivery_order")
        assert writer.execute("PRAGMA user_version").fetchone() == (2,)
        original_history = writer.execute(history).fetchall()
        writer.execute("BEGIN IMMEDIATE")
        page = delivery_bundle.preview_bundle(path, run, _VIEW, offset=1)
        assert page["rows"] == [{"id": "b"}, {"id": "0-later"}]
        assert not page["truncated"]
        target = tmp_path / "legacy.zip"
        delivery_bundle.create_bundle(path, target, run, view=_VIEW)
        with ZipFile(target) as archive:
            delivered = [json.loads(row) for row in archive.read("records.jsonl").splitlines()]
        assert delivered == [{"id": "a"}, {"id": "b"}, {"id": "0-later"}]
        assert not writer.execute(index_info).fetchall()  # Neither reader upgraded the old v2 file.
        writer.rollback()

    with StateStore(path) as state:
        assert [row[2] for row in state.conn.execute(index_info)] == ["run_id", "created_at", "record_id"]
        schema_cookie = state.conn.execute("PRAGMA schema_version").fetchone()[0]
    with StateStore(path) as state:
        assert state.conn.execute("PRAGMA schema_version").fetchone()[0] == schema_cookie
        assert state.conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert [tuple(row) for row in state.conn.execute(history)] == original_history
    assert delivery_bundle.preview_bundle(path, run, _VIEW)["rows"] == delivered
    assert not list(tmp_path.glob(".state.sqlite.pre-v2-*.sqlite"))
