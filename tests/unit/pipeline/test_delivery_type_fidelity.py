from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.utils import json_text
from omnicrawler.pipeline.exporters import _export_delivery
from omnicrawler.state.state_store import StateStore

LONG_ID = 9007199254740993


@pytest.mark.parametrize("reverse", [False, True])
def test_pipeline_exports_long_ids_and_late_parquet_columns(tmp_path, reverse):
    openpyxl = pytest.importorskip("openpyxl")
    parquet = pytest.importorskip("pyarrow.parquet")
    workspace = tmp_path / "work"
    workspace.mkdir()
    raw = {
        "project": {"name": "type-fidelity", "workspace": str(workspace)},
        "source": {"kind": "static_html", "seeds": ["https://example.invalid/"]},
        "outputs": {"csv": False, "xlsx": True, "parquet": True},
    }
    config = AppConfig(tmp_path / "task.yaml", tmp_path, raw, workspace)
    records = [{"identifier": LONG_ID, "count": 12345}, {"identifier": LONG_ID + 1, "count": 12346, "price": 1200}]
    if reverse:
        records.reverse()
    with StateStore(workspace / "state.sqlite3") as state:
        run_id = state.start_run("type-fidelity", "task.yaml")
        with state.conn:
            state.conn.executemany(
                "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                [(str(i), f"https://example.invalid/{i}", "row", "2026-01-01", json.dumps(record), "{}",
                  run_id, f"fp{i}") for i, record in enumerate(records)],
            )
        report = _export_delivery(config, state, run_id)
    table = parquet.read_table(report["files"]["parquet"]).to_pylist()
    assert {row["identifier"]: row["price"] for row in table} == {LONG_ID: None, LONG_ID + 1: 1200}
    workbook = openpyxl.load_workbook(report["files"]["xlsx"], read_only=True)
    try:
        header, *rows = workbook.worksheets[0].values
        assert {row[header.index("identifier")] for row in rows} == {str(LONG_ID), str(LONG_ID + 1)}
        assert {row[header.index("count")] for row in rows} == {12345, 12346}
    finally:
        workbook.close()
    assert any("long integer" in warning for warning in report["warnings"])


def test_table_conversion_xlsx_preserves_long_integer(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    from omnicrawler.services.table_io._excel import _write_xlsx_iter

    path = tmp_path / "records.xlsx"
    report = _write_xlsx_iter([{"id": LONG_ID, "small": 123}], path, {}, columns=["id", "small"], total=1)
    workbook = openpyxl.load_workbook(path, read_only=True)
    try:
        assert list(workbook.worksheets[0].values)[1] == (str(LONG_ID), 123)
    finally:
        workbook.close()
    assert any("long integer" in warning for warning in report["warnings"])


def test_jsonl_rejects_nonfinite_and_preserves_last_valid_output(tmp_path: Path):
    from omnicrawler.services.table_io._jsonl import read_jsonl, write_jsonl

    source = tmp_path / "source.jsonl"
    source.write_text('{"reading":1.25e3}\n{"reading":1e309}\n', encoding="utf-8")
    assert read_jsonl(source, {}) == [{"reading": 1250.0}]
    with pytest.raises(ValueError, match="2"):
        read_jsonl(source, {"on_error": "abort"})
    output = tmp_path / "out.jsonl"
    write_jsonl([{"reading": 42}], output, {})
    previous = output.read_bytes()
    with pytest.raises(ValueError):
        write_jsonl([{"reading": float("inf")}], output, {})
    assert output.read_bytes() == previous
    with pytest.raises(ValueError):
        json_text({"reading": float("inf")})


@pytest.mark.parametrize("reverse", [False, True])
def test_delivery_keeps_literal_nested_and_reserved_fields(tmp_path, reverse):
    from csv import DictReader

    workspace = tmp_path / "work"
    workspace.mkdir()
    raw = {
        "project": {"name": "paths", "workspace": str(workspace)},
        "source": {"kind": "static_html", "seeds": ["https://example.invalid/"]},
        "outputs": {"csv": True, "xlsx": False},
    }
    config = AppConfig(tmp_path / "task.yaml", tmp_path, raw, workspace)
    fields = [("buyer.name", "literal"), ("buyer", {"name": "nested"}), ("record_id", "business")]
    if reverse:
        fields.reverse()
    with StateStore(workspace / "state.sqlite3") as state:
        run_id = state.start_run("paths", "task.yaml")
        with state.conn:
            state.conn.execute(
                "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                ("1", "https://example.invalid/", "row", "2026-01-01", json.dumps(dict(fields)), "{}", run_id, "fp"),
            )
        report = _export_delivery(config, state, run_id)
    columns = {tuple(item["field_path"]): item["column"] for item in report["column_path_overrides"]}
    with open(report["files"]["csv"], encoding="utf-8-sig", newline="") as result:
        row, = DictReader(result)
    assert row["record_id"] == "1"
    assert row[columns[("record_id",)]] == "business"
    assert row[columns[("buyer.name",)]] == "literal"
    assert row[columns[("buyer", "name")]] == "nested"
