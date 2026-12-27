"""Delivery reads one ordered record snapshot, not a second workspace connection."""
from __future__ import annotations

import csv
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.pipeline.exporters import _export_delivery
from omnicrawler.quality.delivery_privacy import DeliveryPrivacy, delivery_privacy_session
from omnicrawler.state import StateStore
from omnicrawler.state.state_store import _ordered_delivery_rows


def _seed(state: StateStore) -> tuple[str, str]:
    first = state.start_run("test", "task.yaml")
    second = state.start_run("test", "task.yaml")
    with state.conn:
        for key, run, created, data in (
            ("z", second, "2026-01-02", {"a.b": "literal", "late": 5, "data.record_id": "extra"}),
            ("b", second, "2026-01-01", {"a": {"b": "nested"}, "record_id": "saved", "n": 1}),
            ("a", second, "2026-01-01", {"sku": "01", "arr": [None, True], "n": 0}),
            ("c", first, "2026-01-01", {"old": True}),
        ):
            state.conn.execute(
                "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (key, run, "fp-" + key, "https://example.invalid/" + key, "item", json.dumps(data), "{}", created),
            )
    return first, second


def test_single_snapshot_sees_no_partial_edit_and_does_not_block_wal_writer(tmp_path):
    with StateStore(tmp_path / "state.sqlite3") as state:
        _, run = _seed(state)
        with state.delivery_record_rows(run) as rows:
            assert next(rows)["record_id"] == "a"
            with closing(sqlite3.connect(state.path, timeout=1)) as writer, writer:
                writer.execute("UPDATE records SET data_json='{}' WHERE record_id='b'")
                writer.execute("DELETE FROM records WHERE record_id='z'")
            saved = list(rows)
        assert not state.conn.in_transaction
        assert [row["record_id"] for row in saved] == ["b", "z"]
        assert json.loads(saved[0]["data_json"])["n"] == 1
        with state.delivery_record_rows(run) as rows:
            assert [(r["record_id"], r["data_json"]) for r in rows if r["record_id"] != "a"] == [("b", "{}")]


def test_record_reader_does_not_open_another_connection_write_or_end_outer_transaction(tmp_path, monkeypatch):
    with StateStore(tmp_path / "state.sqlite3") as state:
        _, run = _seed(state)
        state.conn.execute("BEGIN IMMEDIATE")
        state.conn.execute("UPDATE records SET data_json='{}' WHERE record_id='a'")
        written = state.conn.total_changes
        statements = []
        state.conn.set_trace_callback(statements.append)
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: pytest.fail("must use the owner's snapshot"))
        with pytest.raises(RuntimeError, match="cancelled"), state.delivery_record_rows(run) as rows:
            assert next(rows)["data_json"] == "{}"
            raise RuntimeError("cancelled")
        state.conn.set_trace_callback(None)
        assert state.conn.in_transaction and state.conn.total_changes == written
        assert len(statements) == 1 and statements[0].lstrip().upper().startswith("SELECT ")
        state.conn.rollback()
        with state.delivery_record_rows(run) as rows:
            assert json.loads(next(rows)["data_json"])["sku"] == "01"
        assert not state.conn.in_transaction


@pytest.mark.parametrize("all_runs", [False, True])
def test_staged_delivery_reads_records_once_and_resolves_late_names(tmp_path, monkeypatch, all_runs):
    config = AppConfig(tmp_path / "task.yaml", tmp_path, {
        "project": {"name": "sample", "workspace": str(tmp_path)},
        "extract": {"fields": {"sku": {}, "empty": {}}},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }, tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        first, run = _seed(state)
        previous = state.rows

        def guard(sql, params=()):
            assert "SELECT * FROM RECORDS" not in sql.upper(), "do not load complete raw records into a list"
            return previous(sql, params)

        monkeypatch.setattr(state, "rows", guard)
        statements = []
        state.conn.set_trace_callback(statements.append)
        report = _export_delivery(config, state, None if all_runs else run)
        state.conn.set_trace_callback(None)
        assert sum("SELECT * FROM RECORDS" in sql.upper() for sql in statements) == 1
        assert "stream_coverage" not in report["delivery"]
    files = report["files"]
    records = [json.loads(line) for line in Path(files["jsonl"]).read_text(encoding="utf-8").splitlines()]
    keys = ["a", "b", "c", "z"] if all_runs else ["a", "b", "z"]
    assert [r["record_id"] for r in records] == keys
    assert all("data_json" not in r and "evidence_json" not in r for r in records)
    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        table = csv.DictReader(stream)
        assert table.fieldnames == [
            "record_id", "source_url", "record_type", "created_at", "sku", "empty",
            "arr", "n", "data.a.b", "data.data.record_id", *(["old"] if all_runs else []),
            "a.b", "late", "data.record_id",
        ]
        rows = list(table)
    assert [r["record_id"] for r in rows] == keys
    assert rows[1]["data.a.b"] == "nested" and rows[1]["data.data.record_id"] == "saved"
    assert rows[-1]["a.b"] == "literal" and rows[-1]["late"] == "5"
    with Path(files["quality_csv"]).open(encoding="utf-8-sig", newline="") as stream:
        assert [(r["record_id"], r["run_id"]) for r in csv.DictReader(stream)] == [
            (key, first if key == "c" else run) for key in keys
        ]


@pytest.mark.parametrize("jsonl", [False, True])
def test_late_nonfinite_array_never_replaces_previous_delivery(tmp_path, jsonl):
    config = AppConfig(tmp_path / "task.yaml", tmp_path, {
        "project": {"name": "sample", "workspace": str(tmp_path)},
        "outputs": {"csv": False, "jsonl": jsonl, "xlsx": False},
    }, tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        _, run = _seed(state)
        report = _export_delivery(config, state, run)
        assert "stream_coverage" not in report["delivery"]
        original = {Path(name): Path(name).read_bytes() for name in report["files"].values()}
        with state.conn:
            state.conn.execute("UPDATE records SET data_json=? WHERE record_id='z'", ('{"bad":[1e309]}',))
        with pytest.raises(ValueError, match="Out of range"):
            _export_delivery(config, state, run)
        assert not state.conn.in_transaction
        assert all(path.read_bytes() == content for path, content in original.items())
        assert not list((tmp_path / "output").glob(".delivery-*"))


@pytest.mark.parametrize("current_source", [None, "sse", {"kind": ["sse"]}, {"kind": "rest"}, {"kind": "sse"}])
def test_export_stream_coverage_follows_owning_run_not_current_source(tmp_path, current_source):
    config = AppConfig(tmp_path / "task.yaml", tmp_path, {
        "project": {"name": "sample", "workspace": str(tmp_path)},
        "outputs": {"csv": False, "jsonl": True, "xlsx": False},
    }, tmp_path)
    if current_source is not None:
        config.raw["source"] = current_source
    with StateStore(tmp_path / "state.sqlite3") as state:
        ordinary, stream = _seed(state)
        state.save_checkpoint(stream, "stream_budget", "stream_budget", {
            "source_coverage": "bounded_observation", "maximum_events": 2, "processed_events": 2,
            "event_limit_reached": True, "deadline_reached": False, "skipped_seed": True,
        })
        report = _export_delivery(config, state, stream)["delivery"]
        assert report["stream_coverage"] == "bounded_observation" and report["budget_exhausted"] is True
        assert report["stream_events"] == report["stream_event_limit"] == 2
        for run in (ordinary, None):
            assert "stream_coverage" not in _export_delivery(config, state, run)["delivery"]


@pytest.mark.parametrize("legacy_event", [2, False, "2"])
def test_legacy_stream_export_uses_receipt_without_inventing_allowance(tmp_path, legacy_event):
    config = AppConfig(tmp_path / "task.yaml", tmp_path, {
        "project": {"name": "sample", "workspace": str(tmp_path)},
        "source": {"kind": "rest"},
        "outputs": {"csv": False, "jsonl": True, "xlsx": False},
    }, tmp_path)
    with StateStore(tmp_path / "state.sqlite3") as state:
        _, run = _seed(state)
        state.save_checkpoint(run, "stream_budget", "stream_budget", {
            "source_coverage": "bounded_observation", "maximum_events": True, "processed_events": 1,
            "event_limit_reached": True, "deadline_reached": False, "skipped_seed": True,
        })
        state.save_checkpoint(run, "stream_event", "fixture-stream", {"event_number": legacy_event})
        report = _export_delivery(config, state, run)["delivery"]
    assert "stream_event_limit" not in report and "stream_events" not in report
    if type(legacy_event) is int:
        assert report["stream_coverage"] == "bounded_observation" and report["budget_exhausted"] is None
    else:
        assert "stream_coverage" not in report


def test_owned_cursor_and_existing_writer_keep_order_types_and_one_privacy_tally(tmp_path):
    config = AppConfig(tmp_path / "task.yaml", tmp_path, {
        "project": {"name": "sample", "workspace": str(tmp_path)},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False, "verify_jsonl": True, "verify_records_csv": True},
    }, tmp_path)
    source = "https://owned.invalid/a?api_key=fixture-not-a-secret&sort_key=name"
    public_source = "https://owned.invalid/a?api_key=<redacted>&sort_key=name"
    data = {"sku": "0017", "array": [None, False, 0], "blank": "", "present_null": None, "email": "a@owned.invalid"}
    evidence = {"note": "b@owned.invalid"}
    privacy = DeliveryPrivacy(enabled=True, kinds=frozenset({"email"}))
    with StateStore(tmp_path / "state.sqlite3") as state:
        _, run = _seed(state)
        with state.conn:
            state.conn.execute("UPDATE records SET source_url=?, data_json=?, evidence_json=? WHERE record_id='a'",
                               (source, json.dumps(data), json.dumps(evidence)))
        # Exercise the extracted cursor on an already owned and open snapshot.
        with closing(sqlite3.connect(state.path.as_uri() + "?mode=ro", uri=True)) as snapshot:
            snapshot.row_factory = sqlite3.Row
            snapshot.execute("BEGIN")
            with _ordered_delivery_rows(snapshot, run) as rows:
                saved = [(ordinal, row["record_id"], row["request_fingerprint"], row["run_id"])
                         for ordinal, row in enumerate(rows, 1)]
            assert saved == [(1, "a", "fp-a", run), (2, "b", "fp-b", run), (3, "z", "fp-z", run)]
            assert snapshot.in_transaction and snapshot.total_changes == 0
        # The production writer still uses the ordinary guarded StateStore method.
        with delivery_privacy_session(privacy):
            exported = _export_delivery(config, state, run)
        assert not state.conn.in_transaction
        recorded = state.conn.execute(
            "SELECT source_url,data_json,evidence_json FROM records WHERE record_id='a'"
        ).fetchone()
        assert (recorded[0], json.loads(recorded[1]), json.loads(recorded[2])) == (source, data, evidence)

    files = exported["files"]
    rows = [json.loads(line) for line in Path(files["jsonl"]).read_text(encoding="utf-8").splitlines()]
    assert [(r["record_id"], r["request_fingerprint"], r["run_id"]) for r in rows] == [
        ("a", "fp-a", run), ("b", "fp-b", run), ("z", "fp-z", run),
    ]
    first = rows[0]
    assert set(first) == {"record_id", "run_id", "request_fingerprint", "source_url", "record_type",
                          "created_at", "data", "evidence"}
    assert first["data"] == {**data, "email": "[REDACTED:email]"}
    assert [type(value) for value in first["data"]["array"]] == [type(None), bool, int]
    assert first["evidence"] == {"note": "[REDACTED:email]"}
    assert first["source_url"] == public_source
    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        csv_rows = list(csv.DictReader(stream))
    assert [r["record_id"] for r in csv_rows] == ["a", "b", "z"]
    assert csv_rows[0]["sku"] == "0017" and csv_rows[0]["source_url"] == public_source
    assert csv_rows[1]["data.a.b"] == "nested" and csv_rows[2]["a.b"] == "literal"
    assert exported["privacy"]["counts"] == {"email": 2}
    assert exported["quality"]["pii_candidates"] == {"email": 0, "phone": 0, "id_card_candidate": 0}
    assert exported["delivery"]["jsonl_readback"] == {"status": "matched", "records": 3}
    assert exported["delivery"]["records_csv_readback"] == {"status": "matched", "records": 3}


def test_resume_chain_stops_at_fresh_run_and_ignores_other_config(tmp_path):
    with StateStore(tmp_path / "state.sqlite3") as state:
        old, fresh = _seed(state)
        state.finish_run(old, "cancelled", {})
        state.finish_run(fresh, "cancelled", {})
        unrelated = state.start_run("test", "other.yaml")
        state.finish_run(unrelated, "cancelled", {})
        middle = state.start_run("test", "task.yaml", resume=True)
        state.save_checkpoint(middle, "setup", "setup", {"resume": True})
        state.finish_run(middle, "cancelled", {})
        resumed = state.start_run("test", "task.yaml", resume=True)
        state.save_checkpoint(resumed, "setup", "setup", {"resume": True})
        with state.delivery_record_rows(resumed, include_resumed=True) as rows:
            assert [row["record_id"] for row in rows] == ["a", "b", "z"]
        new = state.start_run("test", "task.yaml")
        state.save_checkpoint(new, "setup", "setup", {"resume": False})
        with state.delivery_record_rows(new, include_resumed=True) as rows:
            assert list(rows) == []
