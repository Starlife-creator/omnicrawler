"""A diagnostic read does not own a caller's SQLite transaction."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.security.audit_chain import AuditChain
from omnicrawler.state import StateStore


def _audits(db: sqlite3.Connection) -> int:
    return db.execute("SELECT COUNT(*) FROM audit_events WHERE action='raw_rows_query'").fetchone()[0]


@pytest.mark.parametrize("begin", ["BEGIN", "BEGIN IMMEDIATE", "SAVEPOINT record_stage_write"])
def test_rows_preserves_caller_rollback_even_with_a_same_named_savepoint(begin: str) -> None:
    with StateStore(Path(":memory:")) as state:
        db = state.conn
        db.execute("CREATE TABLE markers(value)")
        db.execute(begin)
        db.execute("INSERT INTO markers VALUES(1)")
        assert state.rows("SELECT value FROM markers") == [{"value": 1}]
        assert db.in_transaction and _audits(db) == 1
        if begin.startswith("SAVEPOINT"):
            db.execute("ROLLBACK TO record_stage_write")
            db.execute("RELEASE record_stage_write")
        else:
            db.rollback()
        assert db.execute("SELECT 1 FROM markers").fetchone() is None
        assert _audits(db) == 0
        # No enclosing transaction on the next call: its audit must be durable.
        state.rows("PRAGMA user_version")
        assert not db.in_transaction and _audits(db) == 1


def test_failed_audit_rolls_back_only_its_partial_write() -> None:
    with StateStore(Path(":memory:")) as state:
        db = state.conn
        db.execute("CREATE TABLE markers(value)")
        db.execute(
            "CREATE TEMP TRIGGER fail_audit AFTER INSERT ON audit_events BEGIN "
            "INSERT INTO markers VALUES(2); SELECT RAISE(FAIL, 'audit failed'); END"
        )
        db.execute("INSERT INTO markers VALUES(1)")  # Implicit outer transaction.
        assert state.rows("SELECT value FROM markers") == [{"value": 1}]
        assert db.in_transaction and _audits(db) == 0
        db.commit()
        assert db.execute("SELECT value FROM markers").fetchall()[0][0] == 1
        assert state.rows("SELECT 3 AS n") == [{"n": 3}]
        assert not db.in_transaction and _audits(db) == 0


def test_audit_callback_failure_after_insertion_is_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    with StateStore(Path(":memory:")) as state:
        original = state.add_audit_event

        def fail_late(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("late failure")

        monkeypatch.setattr(state, "add_audit_event", fail_late)
        state.conn.execute("BEGIN")
        assert state.rows("SELECT 1 AS n") == [{"n": 1}]
        assert state.conn.in_transaction and _audits(state.conn) == 0
        state.conn.rollback()


def test_engine_rollback_cannot_masquerade_as_a_read_in_the_original_snapshot() -> None:
    with StateStore(Path(":memory:")) as state:
        db = state.conn
        db.execute(
            "CREATE TEMP TRIGGER abort_transaction BEFORE INSERT ON audit_events BEGIN "
            "SELECT RAISE(ROLLBACK, 'engine aborted transaction'); END"
        )
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.DatabaseError):
            state.rows("SELECT 1")
        assert not db.in_transaction


def test_rows_restores_the_enclosing_record_stage_on_query_error() -> None:
    with StateStore(Path(":memory:")) as state:
        run = state.start_run("fixture", "task.yaml")
        with pytest.raises(RuntimeError, match="outer"):
            with state.record_stage_transaction():
                state.save_checkpoint(run, "fixture", "first", {})
                with pytest.raises(sqlite3.OperationalError, match="no such table"):
                    state.rows("SELECT * FROM missing_fixture")
                state.save_checkpoint(run, "fixture", "second", {})
                assert state.conn.in_transaction
                raise RuntimeError("outer")
        assert state.checkpoint(run, "fixture", "first") is None
        assert state.checkpoint(run, "fixture", "second") is None
        assert _audits(state.conn) == 0


def test_writer_lock_survives_rows_and_standalone_audit_persists(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    with StateStore(path) as state, closing(sqlite3.connect(path, timeout=0)) as peer:
        db = state.conn
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        db.execute("CREATE TABLE markers(value)")
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO markers VALUES(7)")
        assert state.rows("SELECT value FROM markers") == [{"value": 7}]
        assert peer.execute("SELECT COUNT(*) FROM markers").fetchone()[0] == 0
        assert _audits(peer) == 0
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            peer.execute("BEGIN IMMEDIATE")
        db.rollback()
        peer.execute("BEGIN IMMEDIATE")
        peer.rollback()
        state.rows("WITH q AS (SELECT 1) SELECT * FROM q")
        assert _audits(peer) == 1


def test_jsonl_is_an_attempt_log_not_a_part_of_sqlite_rollback(tmp_path: Path) -> None:
    path = tmp_path / "attempts.jsonl"
    with StateStore(Path(":memory:")) as state:
        chain = AuditChain(path, strict=True)
        state.attach_audit_chain(chain)
        state.conn.execute("BEGIN")
        state.rows("SELECT 1")
        state.conn.rollback()
        assert _audits(state.conn) == 0
        state.rows("SELECT 2")
        attempts = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
        assert [event["action"] for event in attempts] == ["raw_rows_query", "raw_rows_query"]
        assert chain.verify()["ok"] is True
        stored = state.conn.execute("SELECT chain_seq, record_hash FROM audit_events").fetchall()
        assert [tuple(row) for row in stored] == [(2, attempts[1]["record_hash"])]
