"""Offline, read-back audit samples for complete/failed/empty deliveries."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.export.markdown_exporter import MarkdownExporter
from omnicrawler.pipeline import exporters
from omnicrawler.state import StateStore

SAMPLE = Path(__file__).with_name("fixtures") / "audited_delivery_rows.jsonl"


def _config(tmp, **formats):
    p = tmp / "task.yaml"
    p.write_text(
        "project: {name: sample, workspace: work}\nsource: {kind: static_html, seeds: [https://example.invalid/]}\n"
        "extract: {mode: html, fields: {sku: {selector: h1}}}\n", encoding="utf-8",
    )
    config = load_config(p)
    config.raw["outputs"] = {"csv": True, "jsonl": True, "xlsx": False, **formats}
    return config


def _batch(config, rows):
    with StateStore(config.workspace / "state.sqlite3") as state:
        rid = state.start_run("sample", str(config.path))
        with state.conn:
            for index, data in enumerate(rows):
                state.conn.execute(
                    "INSERT INTO records(record_id, run_id, request_fingerprint, source_url, record_type,"
                    " data_json, evidence_json, created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (f"{rid}-{index}", rid, f"fp{index}", "https://example.invalid/", "sample",
                     json.dumps(data), json.dumps({"example": index}), "now"),
                )
        return exporters.export_all(config, state, rid)


def _bytes(summary):
    return {name: Path(path).read_bytes() for name, path in summary["files"].items()}


@pytest.mark.parametrize("bad, message", [
    ([{"n": 9007199254740993}, {"n": 0.5}], "integer precision"),
    ([{"sku": "new", "SKU": "other"}], "case-insensitive"),
])
def test_bad_duckdb_preflight_preserves_entire_previous_delivery(tmp_path, bad, message):
    pytest.importorskip("duckdb")
    config = _config(tmp_path, duckdb=True)
    original = _batch(config, [{"sku": "old", "n": 1}])
    previous = _bytes(original)
    with pytest.raises(ValueError, match=message):
        _batch(config, bad)
    assert _bytes(original) == previous
    assert not list((config.workspace / "output").glob(".delivery-*"))


def test_late_publish_failure_rolls_back_other_formats_and_reports(tmp_path, monkeypatch):
    config = _config(tmp_path)
    original = _batch(config, [{"sku": "old"}])
    previous = _bytes(original)
    real_replace = Path.replace
    output = config.workspace / "output"

    def fail_on_last(self, target):
        if target == output / "summary.json":
            raise PermissionError("summary in use")
        return real_replace(self, target)

    monkeypatch.setattr(Path, "replace", fail_on_last)
    with pytest.raises(PermissionError, match="in use"):
        _batch(config, [{"sku": "new"}])
    assert _bytes(original) == previous


def test_optional_unavailable_backend_does_not_impose_backend_name_policy(tmp_path):
    config = _config(tmp_path, duckdb=True)
    with patch.dict("sys.modules", {"duckdb": None}):
        summary = _batch(config, [{"sku": "yes", "SKU": "also"}])
    assert "duckdb" not in summary["files"]
    assert any("duckdb" in w.lower() for w in summary["warnings"])
    actual = json.loads(Path(summary["files"]["jsonl"]).read_text(encoding="utf-8"))
    assert actual["data"] == {"sku": "yes", "SKU": "also"}


def test_consecutive_empty_batches_keep_last_binary_products(tmp_path):
    for lib in ("openpyxl", "duckdb", "pyarrow"):
        pytest.importorskip(lib)
    config = _config(tmp_path, csv=False, jsonl=False, xlsx=True, duckdb=True, parquet=True)
    original = _batch(config, [{"sku": "keep"}])
    first = _bytes(original)
    empty = _batch(config, [])
    previous = config.workspace / "output" / "previous"
    backups = {}
    for key in ("xlsx", "duckdb", "parquet"):
        saved, = previous.glob("*_" + Path(original["files"][key]).name)
        assert saved.read_bytes() == first[key]
        assert any(saved.name in w for w in empty["warnings"])
        backups[saved] = saved.read_bytes()
    again = _batch(config, [])
    assert list(again["files"].keys()) == list(empty["files"].keys())
    assert {p: p.read_bytes() for p in previous.iterdir()} == backups


@pytest.mark.parametrize("group", [None, "record_type"])
def test_actual_delivery_data_markdown_keeps_all_table_rows_together(tmp_path, group):
    rows = [json.loads(line)["data"] for line in SAMPLE.read_text(encoding="utf-8").splitlines()]
    summary = _batch(_config(tmp_path), rows)
    files = summary["files"]
    actual_rows = [json.loads(line) for line in Path(files["jsonl"]).read_text(encoding="utf-8").splitlines()]
    single = MarkdownExporter.export_single_record(actual_rows[0], style="list")
    assert "**amount**: 0" in single and "**enabled**: False" in single and "first" in single
    md = MarkdownExporter.export_results(Path(files["csv"]), Path(files["jsonl"]), group_by=group).read_text(encoding="utf-8")
    table_lines = [i for i, line in enumerate(md.splitlines()) if line.startswith("| ")]
    assert table_lines == list(range(table_lines[0], table_lines[0] + 4))
    assert md.index(actual_rows[1]["record_id"]) < md.index("```json")
    assert md.count("**Evidence:") == 2


def test_concurrent_init_winner_is_not_overwritten(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    import yaml

    from omnicrawler.commands import init_project

    # The barrier forces both callers *past* the friendly exists() precheck.
    barrier = Barrier(2, timeout=8)
    create_once = init_project._create_once

    def raced(target, contents):
        barrier.wait()
        return create_once(target, contents)

    monkeypatch.setattr(init_project, "_create_once", raced)
    def draft(template, _):
        return {"project": {"winner": template}}
    monkeypatch.setattr(init_project, "_draft_config", draft)
    def run(template):
        try:
            init_project.execute(template, str(tmp_path), "same")
        except FileExistsError:
            return None
        return template

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, ("first", "second")))
    winner, = [answer for answer in results if answer]
    assert yaml.safe_load((tmp_path / "same.yaml").read_bytes())["project"]["winner"] == winner
    assert [p.name for p in tmp_path.iterdir()] == ["same.yaml"]


def test_locked_rollback_retains_identifiable_original(tmp_path, monkeypatch):
    config = _config(tmp_path)
    old = _batch(config, [{"sku": "old"}])
    previous = _bytes(old)
    replace = Path.replace
    output = config.workspace / "output"

    def lock_one_restore(self, target):
        if target == output / "summary.json" or (
            self.parent.name == ".rollback" and target == output / "records.csv"
        ):
            raise PermissionError("file is open")
        return replace(self, target)

    monkeypatch.setattr(Path, "replace", lock_one_restore)
    with pytest.raises(RuntimeError, match="交付回滚被阻止"):
        _batch(config, [{"sku": "new"}])
    saved, = output.glob(".delivery-*/.rollback/records.csv")
    assert saved.read_bytes() == previous["csv"]
    assert (output / "summary.json").read_bytes() == previous["summary"]
