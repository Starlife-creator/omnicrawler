"""Real result-table / worker wiring; ordering and row bounds, not timing targets."""
from __future__ import annotations

import csv
from threading import Event
from time import monotonic, sleep

import pytest

pytest.importorskip("PySide6.QtWidgets")

from omnicrawler.gui.core import csv_page_index
from omnicrawler.gui.i18n import _
from omnicrawler.gui.views.result_table import ROWS_PER_PAGE, ResultTable


def _wait(app, condition):
    deadline = monotonic() + 10
    while not condition():
        assert monotonic() < deadline, "Qt signal was not delivered"
        app.processEvents()
        sleep(0.002)


def _pause_after_preview(monkeypatch):
    release = Event()
    index = csv_page_index.index_csv_pages

    def paused(path, *, on_first_page, **kwargs):
        def publish(headers, rows):
            on_first_page(headers, rows)
            assert release.wait(10), "test never released the CSV worker"

        return index(path, on_first_page=publish, **kwargs)

    monkeypatch.setattr(csv_page_index, "index_csv_pages", paused)
    return release


def _large_csv(path):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "text"])
        writer.writerow([" first ", '雪\r\n"quoted"'])
        for i in range(1, ROWS_PER_PAGE):
            writer.writerow([i, "x"])
        # A BOM belongs to the file header only; this code point is field data.
        writer.writerow(["\ufefflast", "comma, here"])


def test_preview_is_usable_before_count_and_not_reset_at_completion(qapp, tmp_path, monkeypatch):
    path = tmp_path / "records.csv"
    _large_csv(path)
    release = _pause_after_preview(monkeypatch)
    table = ResultTable()
    model = table._model
    page_reads = []
    read = model._load_page

    def record_read(page):
        page_reads.append(page)
        read(page)

    monkeypatch.setattr(model, "_load_page", record_read)
    try:
        assert table.load_csv(path)
        _wait(qapp, lambda: model.rowCount() == ROWS_PER_PAGE)
        assert model.page_rows[0] == [" first ", '雪\r\n"quoted"']
        assert model.headers == ["id", "text"]
        assert not model.has_index and model.total_pages == 0
        assert table._total_label.text() == "/ …" and not table._page_input.isEnabled()
        assert not table._next_btn.isEnabled() and not table._last_btn.isEnabled()
        assert _("正在索引 CSV 行…") in table._info_label.text()
        assert not table._loading_bar.isHidden()
        table._table.setCurrentIndex(table._proxy.index(0, 0))
        assert table.selected_row_dict()["id"] == " first "
    finally:
        release.set()
    _wait(qapp, lambda: model.has_index)
    assert page_reads == []  # Neither preview nor commit reopens the file on the GUI thread.
    assert table._table.currentIndex().isValid() and table.selected_row_dict()["id"] == " first "
    assert table._total_label.text() == "/ 2" and table._next_btn.isEnabled()
    assert model.total_rows == ROWS_PER_PAGE + 1 and table._loading_bar.isHidden()
    table._next_btn.click()
    assert page_reads == [1] and model.page_rows == [["\ufefflast", "comma, here"]]
    # Returning to the indexed page must agree with the original preview, including padding.
    table._prev_btn.click()
    assert page_reads == [1, 0]
    table._table.setCurrentIndex(table._proxy.index(0, 0))
    assert table.selected_row_dict()["id"] == " first "


@pytest.mark.parametrize("terminal", ["cancel", "fail"])
def test_partial_page_and_selection_are_invalidated_on_terminal_error(qapp, tmp_path, monkeypatch, terminal):
    path = tmp_path / "records.csv"
    _large_csv(path)
    if terminal == "fail":
        with path.open("ab") as f:
            f.write(b"x" * (csv.field_size_limit() + 1))
    release = _pause_after_preview(monkeypatch)
    table = ResultTable()
    model = table._model
    try:
        assert table.load_csv(path)
        _wait(qapp, lambda: model.rowCount() == ROWS_PER_PAGE)
        table._table.setCurrentIndex(table._proxy.index(0, 0))
        assert table.selected_row_dict() is not None
        if terminal == "cancel":
            model._index_worker.requestInterruption()
    finally:
        release.set()
    _wait(qapp, table._loading_bar.isHidden)
    assert table.current_path == path  # standalone refresh can retry
    assert model.rowCount() == model.columnCount() == 0 and not model.has_index
    assert table.selected_row_dict() is None and not table._copy_row_json_btn.isEnabled()
    assert table._total_label.text() == "/ …" and not table._next_btn.isEnabled()
    assert (_("索引已取消") if terminal == "cancel" else _("加载失败：{0}").format("")) in table._info_label.text()


def test_queued_preview_and_totals_from_superseded_csv_are_never_shown(qapp, tmp_path):
    table = ResultTable()
    model = table._model
    seen = []
    model.first_page_ready.connect(lambda: seen.append(model.page_rows))
    for name in ("old", "new"):
        path = tmp_path / f"{name}.csv"
        path.write_text(f"id\r{name}", encoding="utf-8")
        assert table.load_csv(path)
        # Finish without pumping GUI events. Both queues will arrive only after replacement.
        assert model._index_worker.wait(5000)
    _wait(qapp, lambda: model.has_index)
    assert seen == [[["new"]]] and model.page_rows == [["new"]]
    assert model.total_rows == 1 and table._total_label.text() == "/ 1"
