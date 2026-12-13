from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.services.result_working_changes import read_working_changes
from omnicrawler.state import StateStore


def _records(*values: int) -> list[ExtractedRecord]:
    return [ExtractedRecord("https://example.test/items", "item", {"id": number}) for number in values]


def test_committed_cursor_recovers_and_ignores_other_run_and_rollback(tmp_path: Path) -> None:
    db = tmp_path / "state.sqlite3"
    request = CrawlRequest("https://example.test/items")
    with StateStore(db, records_fts_enabled=False, working_records_enabled=True) as store:
        run = store.start_run("current", "task.yaml")
        legacy = store.start_run("older", "older.yaml")
        other = store.start_run("other", "other.yaml")
        with store.conn:
            store.conn.execute("DELETE FROM working_record_streams WHERE run_id=?", (legacy,))
        store.save_records(legacy, request, _records(99), deduplicate_by=("id",))
        with pytest.raises(ValueError, match="no working stream"):
            read_working_changes(db, legacy)
        zero = read_working_changes(db, run)
        assert zero.run_status == "running" and not zero.changes and not zero.more and zero.head == 0
        with pytest.raises(RuntimeError, match="rollback"):
            with store.record_stage_transaction():
                assert store.save_records(run, request, _records(7), deduplicate_by=("id",)) == 1
                assert read_working_changes(db, run, cursor=zero.cursor) == zero
                raise RuntimeError("rollback")
        assert read_working_changes(db, run, cursor=zero.cursor) == zero
        store.save_records(run, request, _records(1, 2, 3), deduplicate_by=("id",))
        page = read_working_changes(db, run, cursor=zero.cursor, limit=2)
        assert len(page.changes) == 2 and page.more
        assert page.head > page.cursor.sequence
        assert all(c.action == "upsert" for c in page.changes)
        assert store.save_records(run, request, _records(1), deduplicate_by=("id",)) == 0
        store.save_records(other, request, _records(42), deduplicate_by=("id",))
        store.finish_run(run, "cancelled", {})
    with StateStore(db) as reopened:
        second = read_working_changes(db, run, cursor=page.cursor, limit=2)
        assert second.run_status == "cancelled" and len(second.changes) == 1 and not second.more
        assert second.head == second.cursor.sequence == page.head
        expected = {r[0] for r in reopened.conn.execute("SELECT record_id FROM records WHERE run_id=?", (run,))}
        assert {c.record_id for c in (*page.changes, *second.changes)} == expected
        end = read_working_changes(db, run, cursor=second.cursor)
        assert not end.changes and end.cursor == second.cursor
        for invalid in (
            replace(end.cursor, stream_id="different"),
            replace(end.cursor, sequence=end.cursor.sequence + 1),
            replace(end.cursor, run_id=other),
            replace(end.cursor, sequence=1 << 63),
        ):
            with pytest.raises(ValueError, match="cursor|stream changed"):
                read_working_changes(db, run, cursor=invalid)
        with pytest.raises(ValueError, match="limit"):
            read_working_changes(db, run, limit=257)


def test_real_record_mutations_register_only_working_invalidations(tmp_path: Path) -> None:
    db = tmp_path / "state.sqlite3"
    request = CrawlRequest("https://example.test/items")
    with StateStore(db, working_records_enabled=True) as store:
        run = store.start_run("current", "task.yaml")
        store.save_records(run, request, _records(1))
        initial = read_working_changes(db, run)
        rid = initial.changes[0].record_id
        with store.conn:
            store.conn.execute("UPDATE records SET data_json=data_json WHERE record_id=?", (rid,))
        assert not read_working_changes(db, run, cursor=initial.cursor).changes
        store.save_records(run, request, _records(2))
        update = read_working_changes(db, run, cursor=initial.cursor)
        # SQLite REPLACE causes an actual remove then insert in this transaction.
        assert [(c.action, c.record_id) for c in update.changes] == [("remove", rid), ("upsert", rid)]
        with store.conn:
            store.conn.execute("UPDATE records SET data_json=? WHERE record_id=?", ('{"id":3}', rid))
        correct = read_working_changes(db, run, cursor=update.cursor)
        assert [(c.action, c.record_id) for c in correct.changes] == [("upsert", rid)]
        with store.conn:
            store.conn.execute("DELETE FROM records WHERE record_id=?", (rid,))
        removed = read_working_changes(db, run, cursor=correct.cursor)
        assert [(c.action, c.record_id) for c in removed.changes] == [("remove", rid)]
        assert not (tmp_path / "output").exists()


def test_read_only_pre_journal_database_reports_unavailable(tmp_path: Path) -> None:
    db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE runs(run_id TEXT PRIMARY KEY, status TEXT)")
    with pytest.raises(ValueError, match="unavailable"):
        read_working_changes(db, "legacy")
    with pytest.raises(sqlite3.OperationalError):
        read_working_changes(tmp_path / "missing.sqlite", "new")
    assert not (tmp_path / "missing.sqlite").exists()



def test_bulk_writer_does_not_journal_ignored_duplicates(tmp_path: Path) -> None:
    db = tmp_path / "state.sqlite3"
    with StateStore(db, records_fts_enabled=True, working_records_enabled=True) as store:
        if not store.fts_enabled:
            pytest.skip("FTS5 unavailable")
        run = store.start_run("bulk", "task.yaml")
        req = CrawlRequest("https://example.test/items")
        records = _records(*range(32), *range(32), *range(32, 73))
        assert store.save_records(run, req, records, deduplicate_by=("id",)) == 73
        changes = read_working_changes(db, run, limit=100).changes
        assert len(changes) == len({item.record_id for item in changes}) == 73
        assert all(item.action == "upsert" for item in changes)
