"""Verify XLSX writer accounting without deriving the readback oracle from writer cells."""
from __future__ import annotations

import json
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.pipeline import exporters
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

openpyxl = pytest.importorskip("openpyxl")

_FIELDS = ("units", "active", "annotation", "amount_as_text")
_NEGATIVE_LONG = -1_000_000_000_000_000
_MAX_NUMERIC = 999_999_999_999_999
_QUALITY_ERROR = 'annotation: ' + 'Y' * 32707


def _source_task(root: Path) -> tuple[Path, str, str]:
    source, work = root / "fixture.json", root / "work"
    source.write_bytes(b"[]")
    task = root / "task.yaml"
    task.write_text(json.dumps({
        "project": {"name": "synthetic writer accounting", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["fixture.json"]},
        "egress": {"enabled": False},
        "extract": {"mode": "json", "fields": {key: {"path": key} for key in _FIELDS}},
        "outputs": {"xlsx": True, "csv": False, "jsonl": True, "verify_jsonl": True,
                    "verify_records_xlsx": True},
    }), encoding="utf8")
    request = CrawlRequest(source.as_uri())
    with StateStore(work / "state.sqlite3") as store:
        prior = store.start_run("synthetic writer accounting", str(task))
        store.save_records(prior, request, [
            ExtractedRecord(source.as_uri(), "record", dict(zip(_FIELDS, (_MAX_NUMERIC, False, "prior", "-1"), strict=True))),
        ])
        store.finish_run(prior, "succeeded", {})
        active = store.start_run("synthetic writer accounting", str(task))
        store.save_records(active, request, [
            ExtractedRecord(source.as_uri(), "record", dict(zip(_FIELDS, (_MAX_NUMERIC, False, None, "-1"), strict=True))),
            ExtractedRecord(
                source.as_uri(), "record", dict(zip(_FIELDS, (_NEGATIVE_LONG, True, "x" * 32707, "+example"), strict=True)),
                {"_quality": {"review_required": True, "validation_errors": [_QUALITY_ERROR],
                              "missing_required": [], "score": 0.25}},
            ),
            ExtractedRecord(source.as_uri(), "record", dict(zip(_FIELDS, (1_000_000_000_000_000, False, "plain", "+1"), strict=True))),
        ])
        store.add_error(active, request, "extract", ValueError("synthetic acquisition warning"), retryable=False)
        store.finish_run(active, "partial_success", {})
    return task, prior, active


def test_main_and_auxiliary_cells_report_conversion_once_and_keep_their_types(tmp_path: Path) -> None:
    task, _, current = _source_task(tmp_path)
    result = ApplicationService(task).export(current)
    assert result["delivery"]["records_xlsx_readback"] == {"status": "matched", "records": 3}
    assert result["delivery"]["jsonl_readback"] == {"status": "matched", "records": 3}
    warnings = result["warnings"]
    assert [v for v in warnings if "long integer cells" in v] == ["XLSX: preserved 2 long integer cells as text"]
    assert len([v for v in warnings if "有 2 个单元格超过" in v and "XLSX" in v]) == 1
    with closing(openpyxl.load_workbook(result["files"]["xlsx"], read_only=True, data_only=False)) as book:
        assert book.sheetnames == ["结构化记录", "质量与复核", "抓取清单", "错误记录"]
        rows = list(book["结构化记录"].iter_rows())
        by_header = [c.value for c in rows[0]]
        unit, active, annotation, text = (by_header.index(k) for k in _FIELDS)
        assert [(r[unit].value, r[unit].data_type) for r in rows[1:]] == [
            (_MAX_NUMERIC, "n"), (str(_NEGATIVE_LONG), "s"), ("1000000000000000", "s"),
        ]
        assert [(r[active].value, r[active].data_type) for r in rows[1:]] == [(False, "b"), (True, "b"), (False, "b")]
        assert rows[1][annotation].value is None and rows[2][annotation].value == "x" * 32700
        assert [r[text].value for r in rows[1:]] == ["-1", "'+example", "+1"]
        quality = list(book["质量与复核"].values)
        assert len(quality) == 4 and quality[2][quality[0].index("validation_errors")] == json.dumps(
            [_QUALITY_ERROR], ensure_ascii=False,
        )[:32700]
        errors = list(book["错误记录"].values)
        assert len(errors) == 2 and errors[1][errors[0].index("message")] == "synthetic acquisition warning"


def test_writer_numeric_type_bug_cannot_be_hidden_by_own_diagnostics(tmp_path: Path, monkeypatch) -> None:
    task, prior, current = _source_task(tmp_path)
    app = ApplicationService(task)
    saved = app.export(prior)
    files = [Path(saved["files"][k]) for k in ("xlsx", "jsonl")]
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files}
    real = exporters._excel_cell
    def wrong(value):
        if type(value) is int and value == _NEGATIVE_LONG:
            # Same decimal spelling, wrong cell kind. Only the writer is altered.
            return value
        return real(value)
    monkeypatch.setattr(exporters, "_excel_cell", wrong)
    with pytest.raises(ValueError, match=r"extraction_results\.xlsx.*第 3 行.*未发布"):
        app.export(current)
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in files} == before
    assert not list((tmp_path / "work/output").glob(".delivery-*"))
