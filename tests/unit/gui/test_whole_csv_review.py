"""Whole-delivery review through the actual desktop model and worker."""
import csv
import json
from time import monotonic, sleep

import pytest

pytest.importorskip("PySide6.QtWidgets")

from omnicrawler.gui.core.csv_page_index import index_csv_pages
from omnicrawler.gui.core.csv_review import CsvGaps, export_gaps
from omnicrawler.gui.views.result_table import ResultTable


def wait_until(app, condition):
    deadline = monotonic() + 10
    while not condition():
        assert monotonic() < deadline
        app.processEvents()
        sleep(0.002)


def test_review_export_and_reload(qapp, tmp_path):
    source = tmp_path / "delivery.csv"
    with source.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["record_id", "title", "price", "hidden"])
        for i in range(3200):
            writer.writerow([i, "=1+2" if i == 1001 else "甲\r\n乙",
                             "　" if i > 1000 and i % 2 else "0", "secret"])
        writer.writerow([3200])
    original = source.read_bytes()
    table = ResultTable()
    table.load_csv(source)
    wait_until(qapp, lambda: table._model.has_index)
    table._search.setText("no match")
    table._gaps.setCurrentIndex(table._gaps.findData(2))
    assert table._model.total_rows == 1101
    assert table._proxy.rowCount() == 1000
    assert table._model.page_rows[0][:2] == ["1001", "=1+2"]
    table._next_btn.click()
    assert table._model.page_rows[-1] == ["3200"]
    assert table._model.page_rows[0][:2] == ["3001", "甲\r\n乙"]
    table.set_column_hidden(3, True)
    out = tmp_path / "review.csv"
    table._save_gaps(out)
    wait_until(qapp, lambda: table._gap_worker is None)
    with out.open(encoding="utf-8-sig", newline="") as f:
        header, *rows = csv.reader(f)
    assert header == ["record_id", "title", "price"]
    assert rows[0][1] == "'=1+2"
    assert rows[-1] == ["3200", "", ""]
    assert [int(r[0]) for r in rows] == [*range(1001, 3200, 2), 3200]
    assert source.read_bytes() == original
    table._gaps.setCurrentIndex(table._gaps.findData(-1))
    assert table._model.total_rows == 1101  # a ragged row counts only once
    table._gaps.setCurrentIndex(0)
    assert table._model.total_rows == 3201
    assert table._model.page_rows[0][0] == "0"
    table.load_csv(source)
    assert not table._gaps.isEnabled()
    wait_until(qapp, lambda: table._model.has_index)
    table.clear("")
    assert not table._gaps.isEnabled()
    table.close()


def test_click_missing_cell_uses_original_record_and_run(qapp, tmp_path):
    source = tmp_path / "data.csv"
    source.write_text("record_id,price,title\n" + "a,0,A\n" * 1200 + "b,,B\n", encoding="utf-8")
    records = tmp_path / "data.jsonl"
    records.write_text("".join(json.dumps({"record_id": "b", "run_id": run, "data": {"price": None, "title": "B"}})
                               + "\n" for run in ("other", "owned")), encoding="utf-8")
    table = ResultTable()
    table.load_csv(source, delivery_evidence=("owned", records))
    wait_until(qapp, lambda: table._model.has_index)
    table._gaps.setCurrentIndex(table._gaps.findData(1))
    table._table.setCurrentIndex(table._proxy.index(0, 1))
    wait_until(qapp, lambda: table._current_evidence_record and table._evidence_worker is None)
    cells = []
    table.cell_selected_for_review.connect(lambda record, field: cells.append(
        (record["run_id"], record["record_id"], field)))
    table._open_in_evidence_view()
    assert cells == [("owned", "b", "price")]
    table._table.setCurrentIndex(table._proxy.index(0, 2))
    table._open_in_evidence_view()
    assert cells[-1] == ("owned", "b", "title")
    table._gaps.setCurrentIndex(0)
    assert table._current_evidence_record is None
    table.close()


def test_no_publish_on_change_cancel_or_conflict(tmp_path):
    path = tmp_path / "data.csv"
    path.write_bytes(b"a,b\r1,\r2,\r")
    target = tmp_path / "review.csv"
    gaps = CsvGaps(path)
    headers, _, _ = index_csv_pages(path, rows_per_page=1, gaps=gaps)
    assert list(gaps.rows(1, 0, 2)) == [["1", ""], ["2", ""]]
    assert export_gaps(gaps, 1, headers, [0], target, lambda: True) == 0
    assert list(tmp_path.iterdir()) == [path]
    before = path.read_bytes()
    with pytest.raises(ValueError):
        export_gaps(gaps, 1, headers, [0], path, lambda: False)
    assert path.read_bytes() == before

    def change():
        path.write_bytes(b"a,b\r3,\r")
        return False

    with pytest.raises(ValueError):
        export_gaps(gaps, 1, headers, [0], target, change)
    assert list(tmp_path.iterdir()) == [path]
    with pytest.raises(ValueError):
        list(gaps.rows(1, 0, 2))


def test_review_budget_never_exposes_partial_matches(tmp_path):
    path = tmp_path / "data.csv"
    path.write_bytes(b"a,b\n1,\n2,\n3,\n")
    gaps = CsvGaps(path, budget=16)
    _, total, pages = index_csv_pages(path, rows_per_page=1, gaps=gaps)
    assert total == len(pages) == 3
    assert gaps.overflow and not gaps.offsets
