"""Offline XLSX fidelity: saved results are data, formulas themselves are never executed."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

openpyxl = pytest.importorskip("openpyxl")

from omnicrawler.services.data_transform import transform_file
from omnicrawler.services.table_io import READERS, WRITERS, _iter_xlsx

SAMPLE = Path(__file__).with_name("fixtures") / "xlsx_formula_cache_rows.xlsx"


def test_saved_zero_false_empty_string_missing_and_real_blanks_are_distinct(caplog):
    stats = {}
    rows = READERS[".xlsx"](SAMPLE, {"_read_stats": stats})
    assert [r["id"] for r in rows] == ["cached", "empty", None, "literal", "error"]
    assert type(rows[0]["amount"]) is int and rows[0]["amount"] == 0
    assert rows[0]["enabled"] is False and rows[0]["memo"] is None
    assert rows[1]["amount"] == "" and rows[2]["memo"] == ""
    assert rows[3]["amount"] == "=looks-like-text" and rows[4]["amount"] == "#N/A"
    assert stats["complete"] is True and stats["rejected_records"] == 2
    assert stats["xlsx_missing_formula_cache_cells"] == 3
    assert stats["xlsx_missing_formula_cache_samples"] == ["Sales!B3", "Sales!C3", "Sales!B4"]
    assert [s["line"] for s in stats["rejection_samples"]] == [3, 4]
    assert "Sales!B3" in caplog.text and "=3+4" not in caplog.text


def test_transform_receipt_matches_readback_and_abort_keeps_output(tmp_path):
    target = tmp_path / "rows.jsonl"
    summary = transform_file(SAMPLE, target, [], on_error="skip")
    assert summary["xlsx_missing_formula_cache_cells"] == 3
    assert summary["xlsx_missing_formula_cache_samples"] == ["Sales!B3", "Sales!C3", "Sales!B4"]
    assert summary["rejected_records"] == 2
    original = target.read_bytes()
    rows = [json.loads(line) for line in original.splitlines()]
    assert len(rows) == 5 and rows[0]["enabled"] is False and rows[0]["amount"] == 0
    with pytest.raises(ValueError, match=r"Sales!B3.*重新计算"):
        transform_file(SAMPLE, target, [], on_error="abort")
    assert target.read_bytes() == original


def test_raw_mode_is_opt_in_and_writer_neutralizes_formula_text(tmp_path, monkeypatch):
    from omnicrawler.services.table_io import _excel
    monkeypatch.setattr(_excel, "_formula_cache_rows", lambda *args: pytest.fail("raw mode needs no cache scan"))
    stats = {}
    rows = READERS[".xlsx"](SAMPLE, {"data_only": False, "_read_stats": stats})
    assert rows[0]["amount"] == "=1-1" and rows[1]["amount"] == "=3+4" and rows[2]["amount"] == "=4+1"
    assert stats["complete"] and not stats["rejected_records"]
    assert "xlsx_missing_formula_cache_cells" not in stats
    target = tmp_path / "plain.xlsx"
    WRITERS[".xlsx"](rows, target, {})
    from contextlib import closing
    with closing(openpyxl.load_workbook(target, read_only=True, data_only=False)) as wb:
        header, row = wb.active.iter_rows(min_row=1, max_row=2)
        amount = row[[c.value for c in header].index("amount")]
        assert amount.data_type == "s" and amount.value == "'=1-1"


def test_stats_complete_only_on_exhaustion_and_only_selected_sheet_is_read():
    stats = {}
    rows = _iter_xlsx(SAMPLE, {"_read_stats": stats})
    assert next(rows)["id"] == "cached"
    rows.close()
    assert stats["complete"] is False
    selected = {}
    result = READERS[".xlsx"](SAMPLE, {"sheet": "Guide", "_read_stats": selected})
    assert result == [{"note": "Offline synthetic cache examples"}]
    assert selected["complete"] and selected["xlsx_missing_formula_cache_cells"] == 0


def test_uncached_header_is_not_invented_even_in_skip_mode(tmp_path):
    source = tmp_path / "headers.xlsx"
    wb = openpyxl.Workbook()
    wb.active.append(["id", '="price"'])
    wb.active.append(["x", 25])
    wb.save(source)
    wb.close()
    for policy in ("abort", "skip"):
        with pytest.raises(ValueError, match="Sheet!B1"):
            READERS[".xlsx"](source, {"on_error": policy})


def test_many_uncached_cells_counted_exactly_while_samples_remain_bounded(tmp_path):
    source = tmp_path / "many.xlsx"
    wb = openpyxl.Workbook(write_only=True)
    sheet = wb.create_sheet("Data")
    sheet.append([f"n{i}" for i in range(15)])
    for _ in range(20):
        sheet.append(["=1+1"] * 15)
    wb.save(source)
    wb.close()
    stats = {}
    assert READERS[".xlsx"](source, {"_read_stats": stats}) == []
    assert stats["rejected_records"] == 20 and stats["xlsx_missing_formula_cache_cells"] == 300
    assert len(stats["rejection_samples"]) == len(stats["xlsx_missing_formula_cache_samples"]) == 10
