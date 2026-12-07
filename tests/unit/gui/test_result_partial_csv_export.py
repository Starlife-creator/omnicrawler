"""Partial CSV deliveries use the clicked page, selection and visible column order."""
from __future__ import annotations

import csv

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QEventLoop, QItemSelectionModel, QTimer
from PySide6.QtWidgets import QFileDialog, QMessageBox

from omnicrawler.gui.views.result_table import ROWS_PER_PAGE, ResultTable


@pytest.mark.parametrize("kind", ["filtered", "selected"])
@pytest.mark.parametrize("switch_during_picker", [False, True], ids=["as-seen", "view-replaced"])
def test_partial_csv_is_the_projection_at_click(qapp, tmp_path, monkeypatch, kind, switch_during_picker):
    source = tmp_path / "records.csv"
    long_text = "x" * 33_000 + "END"
    with source.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["item", "description", "team_note", "amount"])
        writer.writerow(["keep-one", '雪,\r\n"quoted"', "note-A", "0012"])
        writer.writerow(["skip", "not a match", "note-B", "13"])
        writer.writerow(["keep-two", long_text, "note-C", "-10"])
        writer.writerow(["keep-three", "@team", "note-D"])  # ragged trailing amount
        writer.writerows([["skip"]] * (ROWS_PER_PAGE - 4))
        writer.writerow(["keep-on-next-page", "outside this view", "note-E", "19"])

    target = tmp_path / "subset.csv"
    widget = ResultTable()
    assert widget._model.load_file(source)
    widget._update_pagination()
    assert widget._model.total_pages == 2
    assert widget.set_column_hidden(2, True)
    widget._table.horizontalHeader().moveSection(3, 0)
    widget._search.setText("keep")
    assert widget._proxy.rowCount() == 3
    selection = widget._table.selectionModel()
    assert selection is not None
    for row in (0, 2):
        selection.select(widget._proxy.index(row, 0), QItemSelectionModel.SelectionFlag.Select)

    def choose(*_args):
        if switch_during_picker:
            # Native save dialogs run a nested event loop. A completed task can
            # replace the model even though the person hasn't changed selection.
            other = tmp_path / "new-results.csv"
            other.write_text("code,description,team_note,unit\nkeep-new,new,new-note,new-unit\n", encoding="utf-8")
            loop = QEventLoop()
            loaded = []

            def refresh():
                loaded.append(widget._model.load_file(other))
                loop.quit()

            QTimer.singleShot(0, refresh)
            loop.exec()
            assert loaded == [True]
        return str(target), "CSV"

    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose)
    monkeypatch.setattr(QMessageBox, "information", lambda *_: None)
    if kind == "selected":
        assert widget.export_selected_rows_csv() == 2
    else:
        widget._export_filtered_csv()
    with target.open(encoding="utf-8-sig", newline="") as handle:
        actual = list(csv.reader(handle))
    expected = [["amount", "item", "description"], ["0012", "keep-one", '雪,\r\n"quoted"']]
    if kind == "filtered":
        expected.append(["-10", "keep-two", long_text])
    expected.append(["", "keep-three", "'@team"])
    assert actual == expected
    widget.close()


def test_a_focus_cell_without_a_selection_is_not_an_export(qapp, tmp_path):
    source = tmp_path / "records.csv"
    source.write_text("name\napple\n", encoding="utf-8")
    target = tmp_path / "subset.csv"
    widget = ResultTable()
    assert widget._model.load_file(source)
    widget._table.setCurrentIndex(widget._proxy.index(0, 0))
    widget._table.clearSelection()
    assert widget._table.currentIndex().isValid()  # Qt keeps a keyboard cursor.
    assert not widget._table.selectionModel().hasSelection()
    assert widget.export_selected_rows_csv(target) == 0
    assert not target.exists()
    widget.close()
