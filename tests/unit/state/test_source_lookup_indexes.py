"""Per-run source lookups use additive v2 indexes."""
from __future__ import annotations

import sqlite3
from contextlib import closing

from omnicrawler.state.state_store import StateStore


def test_v2_source_lookup_indexes_are_added_on_open(tmp_path):
    path = tmp_path / "state.sqlite3"
    with StateStore(path):
        pass
    indexes = {
        "idx_records_run_fingerprint": ["run_id", "request_fingerprint"],
        "idx_responses_run_fingerprint": ["run_id", "request_fingerprint"],
    }
    with closing(sqlite3.connect(path)) as writer:
        for name in indexes:
            writer.execute(f"DROP INDEX IF EXISTS {name}")
        writer.commit()
        assert writer.execute("PRAGMA user_version").fetchone()[0] == 2
    with StateStore(path) as state:
        for name, columns in indexes.items():
            assert [row[2] for row in state.conn.execute(f"PRAGMA index_info({name})")] == columns
        assert state.conn.execute("PRAGMA user_version").fetchone()[0] == 2
        history = state.conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
        assert [row[0] for row in history] == [2]
