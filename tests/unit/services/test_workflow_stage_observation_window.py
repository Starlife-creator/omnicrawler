"""Stage observation bounds cover every status group from the same recorded run."""
from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.services import workflow_diagnostics
from omnicrawler.state import StateStore, state_store_runs


def test_stage_observation_bounds_include_every_status_group(monkeypatch):
    class DatabaseHint:
        def is_file(self):
            return True

        def resolve(self):
            return self

        def as_uri(self):
            return "file:///owned-fake/state.sqlite3"

    database = DatabaseHint()

    class WorkspaceHint:
        def __truediv__(self, name):
            assert name == "state.sqlite3"
            return database

    config = SimpleNamespace(workspace=WorkspaceHint(),
                             section=lambda part: {"task_id": "owned"} if part == "project" else {})
    state = sqlite3.connect(":memory:")
    state.executescript(
        """
        CREATE TABLE runs(run_id, status, started_at, finished_at);
        CREATE TABLE run_identities(run_id, task_key);
        CREATE TABLE stage_checkpoints(run_id, stage, status, updated_at, idempotency_key, payload_json);
        CREATE TABLE errors(run_id, stage, error_type);
        INSERT INTO runs VALUES ('owned-a', 'running', '2026-01-01T10:00:00+00:00', NULL),
                                 ('owned-b', 'running', '2026-01-01T11:00:00+00:00', NULL);
        INSERT INTO run_identities VALUES ('owned-a','id:owned'),('owned-b','id:owned');
        """
    )
    minute = "2026-01-01T10:"
    suffix = ":00+00:00"
    state.executemany(
        "INSERT INTO stage_checkpoints VALUES (?,?,?,?,?,NULL)",
        [
            ("owned-a", "fetch", "succeeded", minute+"00"+suffix, "begin"),
            ("owned-a", "fetch", "failed", minute+"05"+suffix, "fail"),
            ("owned-a", "fetch", "succeeded", minute+"20"+suffix, "end"),
            ("owned-a", "export", "succeeded", minute+"25"+suffix, "start"),
            ("owned-a", "export", "succeeded", minute+"40"+suffix, "stop"),
            ("owned-a", "legacy", "completed", None, "legacy"),
            ("owned-b", "fetch", "succeeded", "2027-01-01T12:00:00+00:00", "ignored"),
        ],
    )
    state.commit()

    def connect(filename, *, uri=False, timeout=0):
        assert filename == "file:///owned-fake/state.sqlite3?mode=ro"
        assert uri is True and timeout == 2
        return state

    monkeypatch.setattr(workflow_diagnostics.sqlite3, "connect", connect)
    observed = workflow_diagnostics.read_runtime(config, run_id="owned-a")
    assert observed["run_id"] == "owned-a"
    stages = {row["stage"]: row for row in observed["stages"]}

    def shape(name):
        row = stages[name]
        return (row["status"], row["observations"], row["first_observed_at"], row["last_observed_at"])

    assert shape("fetch") == ("failed", 3, minute+"00"+suffix, minute+"20"+suffix)
    assert shape("export") == ("succeeded", 2, minute+"25"+suffix, minute+"40"+suffix)
    assert shape("legacy") == ("completed", 1, None, None)


def test_stage_failure_remains_visible_during_a_different_late_step(tmp_path, monkeypatch):
    timestamps = (f"2026-01-01T00:00:{second:02d}+00:00" for second in range(60))
    monkeypatch.setattr(state_store_runs, "utcnow", lambda: next(timestamps))
    config = AppConfig(
        tmp_path / "owned.yaml", tmp_path,
        {"project": {"name": "owned", "task_id": "owned"}, "source": {"kind": "static_html"}},
        tmp_path,
    )

    def expect_stage(state, run, status, steps):
        report = workflow_diagnostics.describe(config, run_id=run)
        assert report["runtime"]["run_id"] == run
        assert report["runtime"]["status"] == "running"
        fetch = next(item for item in report["stages"] if item["id"] == "fetch")
        assert fetch["runtime_status"] == status
        detail = fetch["runtime_detail"]
        assert {step["step_id"]: step["status"] for step in detail["steps"]} == steps
        assert detail["observations"] == len(steps)
        assert detail["error_types"] == {}
        stamps = [
            state.checkpoint(run, "fetch", "step:" + key.partition(":")[2])["updated_at"]
            for key in steps
        ]
        assert (detail["first_observed_at"], detail["last_observed_at"]) == (min(stamps), max(stamps))

    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("owned", str(config.path), task_id="owned")
        first, later = "fetch:request-a", "fetch:request-b"
        with pytest.raises(ValueError, match="owned fixture"):
            with state.observed_step(run, "fetch", "request-a"):
                expect_stage(state, run, "running", {first: "running"})
                raise ValueError("owned fixture")
        expect_stage(state, run, "failed", {first: "failed"})

        with state.observed_step(run, "fetch", "request-b"):
            expect_stage(state, run, "failed", {first: "failed", later: "running"})
        expect_stage(state, run, "failed", {first: "failed", later: "succeeded"})

        # The same key really does replace its prior observation on retry.
        with state.observed_step(run, "fetch", "request-a"):
            expect_stage(state, run, "running", {first: "running", later: "succeeded"})
        expect_stage(state, run, "succeeded", {first: "succeeded", later: "succeeded"})
