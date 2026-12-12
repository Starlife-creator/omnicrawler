"""Removal facts, notifications and comparison context share the caller's SQLite snapshot."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.core.utils import json_text
from omnicrawler.services.record_deletions import finalize_removed
from omnicrawler.state import StateStore


def _setup(state: StateStore, run: str, scope: str, *, observations: bool = False) -> None:
    settings: dict[str, object] = {"identity_fields": ["id"]}
    if observations:
        settings["coverage"] = "observations"
    state.save_checkpoint(run, "setup", "setup", {"comparison_scope": scope, "semantic_settings": settings})


@pytest.fixture
def sample(tmp_path: Path) -> Iterator[tuple[AppConfig, StateStore, StateStore, str]]:
    raw = {
        "project": {"name": "example", "task_id": "stable"},
        "updates": {"identity_fields": ["id"], "notifications": {
            "enabled": True, "include_removed": True, "webhook_url": "https://fixture.invalid/unused",
        }},
    }
    config = AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path)
    path = tmp_path / "state.sqlite3"
    url = "https://fixture.invalid/items"
    with StateStore(path) as state, StateStore(path) as peer:
        peer.conn.execute("PRAGMA busy_timeout=0")
        assert state.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        state.conn.execute("CREATE TABLE caller(value)")
        for empty in (False, True):
            run = state.start_run("example", "task.yaml", task_id="stable")
            _setup(state, run, "same")
            response = FetchResult(CrawlRequest(url), url, 200, {}, b"[]" if empty else b"data", 0)
            rows = [] if empty else [ExtractedRecord(url, "item", {"id": 1})]
            state.save_response(run, response, None)
            state.save_record_observation(run, response, rows)
            state.track_semantic_changes(run, rows, identity_fields=("id",))
            if not empty:
                state.finish_run(run, "succeeded", {})
        yield config, state, peer, run


def _outputs(db: sqlite3.Connection) -> list[int]:
    return [db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0] for table in (
        "target_deliveries", "semantic_changes WHERE change_type='removed'",
        "stage_checkpoints WHERE stage='record_deletion'", "stage_checkpoints WHERE stage='record_removal'",
    )]


@pytest.mark.parametrize("live", [False, True])
def test_peer_commit_before_begin_binds_coverage_tombstone_and_event_to_one_scope(sample, live):
    config, state, peer, run = sample
    if not live:
        state.finish_run(run, "succeeded", {})
    _setup(state, run, "stale")
    committed: list[bool] = []

    def switch_scope(sql: str) -> None:
        # The trace runs just before SQLite executes BEGIN, not after the lock is acquired.
        if sql.strip().upper() == "BEGIN IMMEDIATE" and not committed:
            _setup(peer, run, "same")
            committed.append(not peer.conn.in_transaction)

    state.conn.set_trace_callback(switch_scope)
    try:
        result = finalize_removed(config, state, run, provisional_collection_status="succeeded" if live else None)
    finally:
        state.conn.set_trace_callback(None)
    assert committed == [True] and result["removed"] == 1 and _outputs(peer.conn) == [1] * 4
    event = json.loads(peer.conn.execute("SELECT body_json FROM target_deliveries").fetchone()[0])
    tomb = json.loads(peer.conn.execute(
        "SELECT payload_json FROM stage_checkpoints WHERE stage='record_deletion'"
    ).fetchone()[0])
    assert peer._observation_context(run) == ("id:stable", "same")
    assert event["comparison_scope"] == tomb["comparison_scope"] == "same"
    key = [run, "id:stable", "same", tomb["record_type"], tomb["identity"], "removed"]
    assert event["event_id"] == uuid.uuid5(uuid.NAMESPACE_URL, json_text(key)).hex


@pytest.mark.parametrize("observations", [False, True])
def test_peer_blocked_at_context_read_and_observations_cannot_confirm_absence(sample, monkeypatch, observations):
    config, state, peer, run = sample
    _setup(state, run, "same", observations=observations)
    original = state._observation_context
    attempts: list[tuple[str, str]] = []

    def resolve(run_id: str) -> tuple[str, str]:
        pair = original(run_id)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            _setup(peer, run, "different")
        attempts.append(pair)
        return pair

    monkeypatch.setattr(state, "_observation_context", resolve)
    result = finalize_removed(config, state, run, provisional_collection_status="succeeded")
    assert attempts == [("id:stable", "same")]
    assert _outputs(peer.conn) == ([0, 0, 0, 1] if observations else [1] * 4)
    assert ("observation_only_coverage" in result["reasons"]) == observations


@pytest.mark.parametrize("begin", ["BEGIN", "BEGIN IMMEDIATE", "SAVEPOINT finalize_removed"])
def test_success_and_cached_replay_do_not_own_the_outer_transaction(sample, begin):
    config, state, peer, run = sample
    db = state.conn
    db.execute(begin)
    db.execute("INSERT INTO caller VALUES(1)")
    result = finalize_removed(config, state, run, provisional_collection_status="succeeded")
    assert result["removed"] == 1 and db.in_transaction
    assert finalize_removed(config, state, run) == result
    assert db.in_transaction and _outputs(db) == [1] * 4 and _outputs(peer.conn) == [0] * 4
    if begin.startswith("SAVEPOINT"):
        db.execute("ROLLBACK TO finalize_removed")
        db.execute("RELEASE finalize_removed")
    else:
        db.rollback()
    assert _outputs(db) == [0] * 4 and not db.in_transaction
    assert db.execute("SELECT 1 FROM audit_events WHERE action='raw_rows_query'").fetchone() is None
    assert db.execute("SELECT 1 FROM caller").fetchone() is None


@pytest.mark.parametrize("cached", [True, False])
def test_existing_receipt_or_missing_scope_does_not_touch_caller_or_receipt(sample, cached):
    config, state, peer, run = sample
    old = {"removed": 2, "legacy": ["kept"]}
    if cached:
        state.save_checkpoint(run, "record_removal", "finalize", old)
    else:
        _setup(state, run, "")
    db = state.conn
    db.execute("BEGIN")
    db.execute("INSERT INTO caller VALUES(1)")
    changes = db.total_changes
    result = finalize_removed(config, state, run)
    assert result == (old if cached else {"removed": 0, "reasons": ["stable_identity_required"]})
    assert db.in_transaction and db.total_changes == changes
    db.rollback()
    assert peer.conn.execute("SELECT 1 FROM caller").fetchone() is None
    assert _outputs(peer.conn) == [0, 0, 0, int(cached)]


@pytest.mark.parametrize("mode", ["FAIL", "ROLLBACK"])
def test_late_sql_failure_preserves_original_error_and_any_live_caller(sample, mode):
    config, state, peer, run = sample
    db = state.conn
    db.execute(
        "CREATE TEMP TRIGGER reject BEFORE INSERT ON stage_checkpoints WHEN NEW.stage='record_removal' "
        f"BEGIN SELECT RAISE({mode}, 'receipt rejected'); END"
    )
    db.execute("BEGIN")
    db.execute("INSERT INTO caller VALUES(1)")
    with pytest.raises(sqlite3.IntegrityError, match="receipt rejected"):
        finalize_removed(config, state, run, provisional_collection_status="succeeded")
    assert _outputs(db) == [0] * 4 and db.in_transaction == (mode == "FAIL")
    db.commit()
    assert _outputs(peer.conn) == [0] * 4
    assert peer.conn.execute("SELECT COUNT(*) FROM caller").fetchone()[0] == int(mode == "FAIL")


def test_record_stage_still_owns_rollback(sample):
    config, state, peer, run = sample
    with pytest.raises(RuntimeError, match="caller stopped"):
        with state.record_stage_transaction():
            assert finalize_removed(config, state, run, provisional_collection_status="succeeded")["removed"] == 1
            assert _outputs(state.conn) == [1] * 4 and _outputs(peer.conn) == [0] * 4
            raise RuntimeError("caller stopped")
    assert _outputs(state.conn) == [0] * 4


def test_stale_deferred_snapshot_requires_caller_restart_before_retry(sample):
    config, state, peer, run = sample
    db = state.conn
    db.execute("BEGIN")
    assert state._observation_context(run) == ("id:stable", "same")
    _setup(peer, run, "other")
    with pytest.raises(sqlite3.OperationalError) as err:
        finalize_removed(config, state, run, provisional_collection_status="succeeded")
    assert err.value.sqlite_errorcode == sqlite3.SQLITE_BUSY_SNAPSHOT
    assert db.in_transaction and state._observation_context(run) == ("id:stable", "same")
    assert _outputs(peer.conn) == [0] * 4
    db.rollback()
    result = finalize_removed(config, state, run, provisional_collection_status="succeeded")
    assert result["removed"] == 0 and "scope_changed_or_unknown" in result["reasons"]
    assert _outputs(peer.conn) == [0, 0, 0, 1]
