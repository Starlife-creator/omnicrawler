"""A same-run check may narrow by source only while cross-source identity is impossible."""

import json
import sqlite3
from pathlib import Path

import pytest

from omnicrawler.core.models import ExtractedRecord
from omnicrawler.quality.semantic_changes import stored_record_identity
from omnicrawler.state import StateStore
from omnicrawler.state.schema import SCHEMA

KEY = ("sku",)
A = "https://catalog.invalid/a"
B = "https://catalog.invalid/b"


def _row(source: str, sku: object, value: object = 0) -> ExtractedRecord:
    return ExtractedRecord(source, "item", {"sku": sku, "value": value})


@pytest.mark.parametrize("mode", ["explicit", "weak-title", "weak-hash"])
def test_same_cycle_unique_keys_do_not_rescan_the_growing_run(tmp_path: Path, mode: str) -> None:
    def measure(n: int) -> int:
        with StateStore(tmp_path / f"{n}.sqlite3") as state:
            run = state.start_run("fixture", "task.yaml", task_id="stable")
            rows = [_row(A, f"item-{i}") for i in range(n)]
            if mode == "weak-title":
                for row in rows:
                    row.data["title"] = row.data["sku"]
            ticks = 0

            def progress() -> int:
                nonlocal ticks
                ticks += 1
                return 0

            state.conn.set_progress_handler(progress, 100)
            try:
                changes = state.track_semantic_changes(run, rows, identity_fields=KEY if mode == "explicit" else ())
            finally:
                state.conn.set_progress_handler(None, 0)
            assert len(changes) == n
            return ticks

    # Count the entire semantic write, not a copied SQL expression or a noisy wall clock.
    small = measure(64)
    assert 0 < measure(256) < 6 * small


def test_second_source_changes_the_rest_of_the_batch_and_rolls_back(tmp_path: Path) -> None:
    with StateStore(tmp_path / "db") as state:
        run = state.start_run("fixture", "task.yaml")
        with pytest.raises(ValueError, match="冲突"):
            state.track_semantic_changes(
                run, [_row(A, "first"), _row(B, "next", True), _row(A, "next", 1)], identity_fields=KEY
            )
        assert not state.rows("SELECT 1 FROM entity_observations")
        assert not state.rows("SELECT 1 FROM semantic_changes")
        assert not state.rows("SELECT 1 FROM record_versions")
        changes = state.track_semantic_changes(run, [_row(A, "sku"), _row(B, "sku")], identity_fields=KEY)
        assert len(changes) == 1
        assert state.rows("SELECT source_url FROM entity_observations ORDER BY id") == [
            {"source_url": A}, {"source_url": B}
        ]
        with pytest.raises(ValueError, match="冲突"):
            state.track_semantic_changes(run, [_row(B, "sku", True)], identity_fields=KEY)


@pytest.mark.parametrize(("first", "later"), [(A, B), (B, A), ("", B), (B, "")])
def test_run_not_scope_controls_existing_cross_source_collision(tmp_path: Path, first: str, later: str) -> None:
    with StateStore(tmp_path / "db") as state:
        run = state.start_run("fixture", "task.yaml", task_id="stable")
        state.save_checkpoint(run, "setup", "setup", {"comparison_scope": "prior"})
        state.track_semantic_changes(run, [_row(first, 1)], identity_fields=KEY)
        state.save_checkpoint(run, "setup", "setup", {"comparison_scope": "current"})
        with pytest.raises(ValueError, match="冲突"):
            state.track_semantic_changes(run, [_row(later, 1.0, True)], identity_fields=KEY)
        assert state.track_semantic_changes(run, [_row(later, 1.0)], identity_fields=KEY) == []
        assert state.rows("SELECT source_url,comparison_scope FROM entity_observations ORDER BY id") == [
            {"source_url": first, "comparison_scope": "prior"},
            {"source_url": later, "comparison_scope": "current"},
        ]


def test_weak_sources_and_typed_values_do_not_collapse(tmp_path: Path) -> None:
    with StateStore(tmp_path / "db") as state:
        run = state.start_run("fixture", "task.yaml")
        weak = [ExtractedRecord(source, "item", {"title": "same", "x": x}) for source, x in [(A, 1), (B, True)]]
        assert len(state.track_semantic_changes(run, weak)) == 2
        assert state.track_semantic_changes(run, weak) == []
        with pytest.raises(ValueError, match="冲突"):
            state.track_semantic_changes(run, [ExtractedRecord(A, "item", {"title": "same", "x": True})])
        values = [True, 1, 1.0, "1", "01", False, 0, -0.0, "0"]
        assert len(state.track_semantic_changes(run, [_row(A, v) for v in values], identity_fields=KEY)) == 7
        state.track_semantic_changes(run, [_row(A, "optional", None)], identity_fields=KEY)
        with pytest.raises(ValueError, match="冲突"):
            state.track_semantic_changes(run, [ExtractedRecord(A, "item", {"sku": "optional"})], identity_fields=KEY)
        with pytest.raises(ValueError, match="冲突"):
            state.track_semantic_changes(run, [_row(B, "optional", "")], identity_fields=KEY)


def test_null_parameter_is_never_a_wildcard_for_a_weak_identity(tmp_path: Path) -> None:
    with StateStore(tmp_path / "db") as state:
        run = state.start_run("fixture", "task.yaml")
        state.track_semantic_changes(run, [ExtractedRecord(A, "item", {"title": "same", "value": 1})])
        invalid = ExtractedRecord(None, "item", {"title": "same", "value": 2})  # type: ignore[arg-type]
        with pytest.raises(sqlite3.IntegrityError):
            state.track_semantic_changes(run, [invalid])
        state.track_semantic_changes(run, [_row(A, "sku", 1)], identity_fields=KEY)
        with pytest.raises(ValueError, match="冲突"):
            state.track_semantic_changes(run, [_row(None, "sku", 2)], identity_fields=KEY)  # type: ignore[arg-type]


def test_legacy_nullable_source_cannot_hide_an_explicit_conflict(tmp_path: Path) -> None:
    # A deliberately permissive v2 fixture, not a claim that fresh DBs allow NULL sources.
    path = tmp_path / "legacy.sqlite3"
    prefix, separator, tail = SCHEMA.partition("CREATE TABLE IF NOT EXISTS entity_observations (")
    assert separator
    conn = sqlite3.connect(path)
    try:
        conn.executescript(prefix + separator + tail.replace("source_url TEXT NOT NULL", "source_url TEXT", 1))
        conn.execute("PRAGMA user_version=2")
    finally:
        conn.close()
    with StateStore(path) as state:
        run = state.start_run("fixture", "task.yaml")
        data = {"sku": "A", "value": 1}
        state.conn.execute(
            "INSERT INTO entity_observations(run_id,task_key,comparison_scope,source_url,record_type,"
            "identity,data_json,observed_at) VALUES(?,?,?,NULL,?,?,?,?)",
            (run, "legacy:fixture", "", "item", stored_record_identity(data, identity_fields=KEY), json.dumps(data), "now"),
        )
        state.conn.commit()
        with pytest.raises(ValueError, match="冲突"):
            state.track_semantic_changes(run, [_row(A, "A", 2)], identity_fields=KEY)
        assert state.rows("SELECT source_url FROM entity_observations") == [{"source_url": None}]
