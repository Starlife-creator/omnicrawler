"""MIME routing for declared local CSV/TSV: Windows registry associations are not file formats."""
from __future__ import annotations

import csv
import io
import json
import mimetypes
import sqlite3
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from omnicrawler.core.config import AppConfig, load_config
from omnicrawler.core.models import ExtractedRecord, ProcessResult
from omnicrawler.extraction.extractors import choose_processor
from omnicrawler.pipeline import Pipeline
from omnicrawler.sources.local_files import fetch, seed


def _local_result(tmp_path: Path, name: str, body: bytes):
    (tmp_path / name).write_bytes(body)
    cfg = AppConfig(tmp_path / "task.yaml", tmp_path, {"source": {"kind": "file", "local_files": [name]}}, tmp_path / "work")
    req, = seed(cfg)
    return fetch(cfg, req)


@pytest.mark.parametrize(("name", "data", "expected"), [
    ("work.CSV", "id,数目\r\nA,7\r\n".encode("gb18030"), "text/csv"),
    ("tab.TsV", b"a\tb\r\nx\ty\r\n", "text/tab-separated-values"),
    ("utf16.csv", "name,qty\n商品,2".encode("utf-16"), "text/csv"),
    ("utf32.tsv", "a\tb\nc\td".encode("utf-32"), "text/tab-separated-values"),
])
def test_declared_text_routes_independently_of_windows_registry(tmp_path, monkeypatch, name, data, expected):
    monkeypatch.setattr(mimetypes, "guess_type", lambda *_: ("application/vnd.ms-excel", None))
    result = _local_result(tmp_path, name, data)
    assert result.body == data and result.content_type == expected
    assert choose_processor(result) == "text"


def test_workbook_and_binary_payloads_remain_attachments(tmp_path, monkeypatch):
    book = io.BytesIO()
    with ZipFile(book, "w") as package:
        package.writestr("xl/workbook.xml", "<workbook/>")
    workbook = book.getvalue()
    monkeypatch.setattr(mimetypes, "guess_type", lambda *_: ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", None))
    for filename, data in [("ledger.xlsx", workbook), ("misnamed.csv", workbook),
                           ("legacy.csv", bytes.fromhex("d0cf11e0a1b11ae1")), ("bytes.tsv", b"col\na\x00b"),
                           ("document.csv", b"%PDF-1.4\n"), ("broken.csv", b"\xff\xfeA")]:
        result = _local_result(tmp_path, filename, data)
        assert result.body == data
        assert result.request.kind == "asset" or choose_processor(result) == "binary"
        if filename == "ledger.xlsx":
            assert result.content_type == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def test_plain_csv_reaches_configured_processor_and_final_records(tmp_path, monkeypatch):
    # Do not duplicate a market processor in the core: this tiny fixture verifies dispatch.
    class Rows:
        def process(self, fetched):
            assert fetched.content_type == "text/csv"
            records = [ExtractedRecord(fetched.final_url, "csv_row", row) for row in
                       csv.DictReader(io.StringIO(fetched.body.decode("utf8")))]
            return ProcessResult(records=records, requests=[])

    original = mimetypes.guess_type
    monkeypatch.setattr(mimetypes, "guess_type", lambda name, *a, **k:
                        ("application/vnd.ms-excel", None) if name.casefold().endswith(".csv") else original(name, *a, **k))
    (tmp_path / "orders.csv").write_text("sku,title\nAX,First\nBZ,Second\n", "utf-8")
    task = {"project": {"name": "local-csv", "root": ".", "workspace": "work"},
            "source": {"kind": "file", "local_files": ["orders.csv"]},
            "extract": {"mode": "csv-fixture"},
            "outputs": {"jsonl": True, "csv": False, "xlsx": False}}
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(task), "utf-8")
    cfg = load_config(path)
    assert cfg.workspace == (tmp_path / "work").resolve()
    with Pipeline(cfg) as pipeline:
        pipeline.registry.register_processor("csv-fixture", lambda *_: Rows())
        report = pipeline.run()
    assert report["status"] == "succeeded" and report["records"] == 2
    with closing(sqlite3.connect(cfg.workspace / "state.sqlite3")) as db:
        stored = [json.loads(row[0]) for row in db.execute(
            "SELECT data_json FROM records WHERE run_id=? AND record_type='csv_row'", (report["run_id"],)
        )]
        assert db.execute("SELECT count(*) FROM artifacts WHERE run_id=?", (report["run_id"],)).fetchone() == (0,)
    exported = [json.loads(line)["data"] for line in (cfg.workspace / "output/records.jsonl").read_text("utf-8").splitlines()]
    assert len(stored) == len(exported) == 2
    expected = {("AX", "First"), ("BZ", "Second")}
    assert {(r["sku"], r["title"]) for r in stored} == {(r["sku"], r["title"]) for r in exported} == expected
