from __future__ import annotations

import time
from pathlib import Path

import pytest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.state import StateStore


def test_working_dialog_displays_only_the_bound_run_and_stops_on_close(tmp_path: Path) -> None:
    qt = pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.views.working_records_dialog import WorkingRecordsDialog

    app = qt.QApplication.instance() or qt.QApplication([])
    parent = qt.QWidget()
    db = tmp_path / "state.sqlite3"
    request = CrawlRequest("https://example.test/items")
    with StateStore(db, working_records_enabled=True) as state:
        current = state.start_run("live", "current.yaml")
        older = state.start_run("other", "other.yaml")
        state.save_records(older, request, [ExtractedRecord(request.url, "owned", {"value": "old-secret"})])
        state.save_records(current, request, [ExtractedRecord(request.url, "owned", {"value": "current"})])
        dialog = WorkingRecordsDialog(db, current, parent)
        try:
            limit = time.monotonic() + 5
            while not dialog._table.rowCount() and time.monotonic() < limit:
                app.processEvents()
                time.sleep(0.01)
            assert dialog._table.rowCount() == 1
            assert "current" in dialog._table.item(0, 2).text()
            assert "old-secret" not in dialog._table.item(0, 2).text()
            dialog.reject()
            app.processEvents()
            assert not dialog._timer.isActive() and dialog._closed.is_set()
        finally:
            dialog.reject()
            parent.close()
            app.processEvents()
