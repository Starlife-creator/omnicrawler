from __future__ import annotations

from pathlib import Path

import pytest


def test_exact_cell_focus_survives_proxy_sort_and_requires_delivery_owner(tmp_path: Path) -> None:
    qt = pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtCore import QModelIndex, Qt

    from omnicrawler.gui.views.professional_review import EvidenceView
    from omnicrawler.gui.views.result_table import ResultTable

    app = qt.QApplication.instance() or qt.QApplication([])
    table, view = ResultTable(), EvidenceView()
    csv = tmp_path / "records.csv"
    csv.write_text("record_id,title,price,missing\na,A,,\nb,B,0,\n", encoding="utf-8")
    jsonl = tmp_path / "records.jsonl"
    jsonl.write_text("", encoding="utf-8")
    assert table._model.load_file(csv)
    table._filepath = csv
    table._delivery_evidence = ("owned", jsonl)
    a = {"record_id": "a", "run_id": "owned", "data": {"title": "A", "price": None},
         "evidence": {"missing": {"matches": 0}}}
    b = {"record_id": "b", "run_id": "owned", "data": {"title": "B", "price": 0}}
    table._evidence_cache.update({"a": a, "b": b})
    fields: list[tuple[str, str]] = []
    rows: list[str] = []

    def open_cell(record, field):
        fields.append((record["record_id"], field))
        view.show_record(record, focus_field=field)

    table.cell_selected_for_review.connect(open_cell)
    table.record_selected_for_review.connect(lambda record: rows.append(record["record_id"]))
    try:
        title = table._model.headers.index("title")
        price = table._model.headers.index("price")
        table._proxy.sort(title, Qt.SortOrder.DescendingOrder)
        table._show_evidence(table._proxy.index(0, price), QModelIndex())
        table._open_in_evidence_view()
        assert fields == [("b", "price")]
        current = view._field_table.currentRow()
        assert view._field_table.item(current, 0).text() == "price"
        assert view._field_table.item(current, 1).text() == "0"

        table._show_evidence(table._proxy.index(1, price), QModelIndex())
        table._open_in_evidence_view()
        assert fields[-1] == ("a", "price")
        assert view._field_table.item(view._field_table.currentRow(), 1).text() == "null"
        missing = table._model.headers.index("missing")
        table._show_evidence(table._proxy.index(1, missing), QModelIndex())
        table._open_in_evidence_view()
        assert fields[-1] == ("a", "missing") and "null" in view._evidence_text.toPlainText()

        table._delivery_evidence = None
        table._show_evidence(table._proxy.index(0, price), QModelIndex())
        table._open_in_evidence_view()
        assert rows == ["b"] and fields[-1] == ("a", "missing")
    finally:
        table.close()
        view.close()
        app.processEvents()
