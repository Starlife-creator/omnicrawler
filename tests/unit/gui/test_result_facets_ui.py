"""Offline Qt coverage for whole-run quality facets, separate from CSV paging."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from threading import Event, get_ident
from time import monotonic, sleep

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

from omnicrawler.gui.views import result_facets_dialog
from omnicrawler.gui.views.result_facets_dialog import ResultFacetsDialog
from omnicrawler.gui.views.result_table import ResultTable
from omnicrawler.services.result_facets import QualitySnapshot, load_quality_snapshot
from omnicrawler.state.schema import SCHEMA

_APP: QApplication | None = None


@pytest.fixture(autouse=True)
def app(monkeypatch: pytest.MonkeyPatch) -> QApplication:
    global _APP
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _APP = QApplication.instance() or QApplication([])
    return _APP


def _wait(predicate: Callable[[], bool]) -> None:
    deadline = monotonic() + 3
    while not predicate():
        assert monotonic() < deadline, "Expected a queued GUI state change"
        QCoreApplication.processEvents()
        sleep(0.005)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "state.sqlite3"
    valid = json.dumps({"_quality": {
        "review_required": False, "missing_required": [], "validation_errors": [],
    }})
    review = valid.replace("false", "true")
    with closing(sqlite3.connect(path)) as con, con:
        con.executescript(SCHEMA)
        con.executemany(
            "INSERT INTO runs(run_id,project_name,config_path,started_at,status) VALUES(?,'p','x',?,'ok')",
            [("requested", "2020-01-01"), ("newest", "2020-02-01"), ("empty", "2020-03-01")],
        )
        con.executemany(
            "INSERT INTO records VALUES(?, ?, 'fp', 'local:fixture', 'demo', ?, ?, 'now')",
            [
                *((f"good-{i}", "requested", "{}", valid) for i in range(101)),
                ("manual", "requested", '{"title":"onscreen fixture"}', review),
                ("unknown", "requested", "{}", "{}"),
                ("wrong-run", "newest", "{}", valid),
            ],
        )
    return path


def test_toolbar_asks_for_explicit_run_and_does_not_change_csv(db: Path) -> None:
    csv = db.parent / "output" / "records.csv"
    csv.parent.mkdir()
    csv.write_text("record_id,title\ncsv-row,CSV only\n", encoding="utf-8")
    table = ResultTable()
    try:
        assert table.load_csv(csv)
        _wait(lambda: table._model.total_rows == 1)
        table._quality_facets_button.click()
        dialog = table.findChild(ResultFacetsDialog)
        assert dialog is not None
        assert dialog.run_edit.text() == ""
        assert not dialog.load_button.isEnabled()
        assert not dialog.status_filter.isEnabled()
        assert "未计算" in dialog.summary.text()
        dialog.run_edit.setText("requested")
        dialog.load_button.click()
        _wait(dialog.status_filter.isEnabled)
        assert "requested" in dialog.summary.text()
        assert "未评估 1" in dialog.summary.text()
        assert dialog.next_button.isEnabled()
        dialog.next_button.click()
        assert dialog.table.item(0, 0).text() == "good-100"
        assert dialog.table.rowCount() == 3
        dialog.status_filter.setCurrentIndex(dialog.status_filter.findData("unassessed"))
        assert dialog.table.rowCount() == 1
        assert dialog.table.item(0, 0).text() == "unknown"
        assert table._model.page_rows == [["csv-row", "CSV only"]]
        dialog.close()
    finally:
        table.close()


def test_counts_drilldown_and_preview_are_same_snapshot_after_database_changes(db: Path) -> None:
    dialog = ResultFacetsDialog(db, run_id="requested")
    try:
        dialog.load_button.click()
        _wait(dialog.status_filter.isEnabled)
        summary = dialog.summary.text()
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("DELETE FROM records WHERE record_id='manual'")
        dialog.status_filter.setCurrentIndex(dialog.status_filter.findData("review"))
        assert dialog.summary.text() == summary
        assert dialog.table.item(0, 0).text() == "manual"
        dialog.table.setCurrentCell(0, 0)
        assert "onscreen fixture" in dialog.preview.toPlainText()
    finally:
        dialog.close()


def test_unavailable_is_not_zero_and_a_computed_empty_run_is_zero(db: Path) -> None:
    dialog = ResultFacetsDialog(db, run_id="missing")
    try:
        dialog.load_button.click()
        _wait(dialog.load_button.isEnabled)
        assert "未计算" in dialog.summary.text()
        assert "状态库中没有此运行 ID" in dialog.summary.text()
        assert not dialog.status_filter.isEnabled()
        dialog.run_edit.setText("empty")
        dialog.load_button.click()
        _wait(dialog.status_filter.isEnabled)
        assert "共 0 条" in dialog.summary.text()
        assert dialog.table.rowCount() == 0
    finally:
        dialog.close()


def test_budget_is_not_displayed_as_a_partial_or_empty_snapshot(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def tight_budget(path: Path, run_id: str, **kwargs):
        return load_quality_snapshot(path, run_id, max_records=1, **kwargs)

    monkeypatch.setattr(result_facets_dialog, "load_quality_snapshot", tight_budget)
    dialog = ResultFacetsDialog(db, run_id="requested")
    try:
        dialog.load_button.click()
        _wait(dialog.load_button.isEnabled)
        assert "记录数超过统计上限" in dialog.summary.text()
        assert "未计算" in dialog.summary.text() and "共 0 条" not in dialog.summary.text()
        assert not dialog.status_filter.isEnabled()
        assert dialog.table.rowCount() == 0
    finally:
        dialog.close()


def test_loading_off_thread_and_closing_cancels_without_waiting(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release, stopped = Event(), Event(), Event()
    caller = get_ident()
    observed: list[tuple[int, bool]] = []

    def delayed(_db, _id, *, cancelled):
        entered.set()
        release.wait(4)
        observed.append((get_ident(), cancelled()))
        stopped.set()
        return load_quality_snapshot(db, "requested", cancelled=cancelled)

    monkeypatch.setattr(result_facets_dialog, "load_quality_snapshot", delayed)
    dialog = ResultFacetsDialog(db, run_id="requested")
    try:
        dialog.open()
        dialog.load_button.click()
        _wait(entered.is_set)
        assert not dialog.load_button.isEnabled()
        assert not release.is_set()
        dialog.close()  # returns while the synthetic DB job is still waiting
        assert not stopped.is_set()
    finally:
        release.set()
        _wait(stopped.is_set)
    thread_id, cancelled = observed[0]
    assert thread_id != caller and cancelled

def test_destroying_parent_also_cancels_running_job(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entered, release, stopped = Event(), Event(), Event()
    observed: list[bool] = []

    def delayed(_db, _id, *, cancelled):
        entered.set()
        release.wait(4)
        observed.append(cancelled())
        stopped.set()
        return load_quality_snapshot(db, "requested", cancelled=cancelled)

    monkeypatch.setattr(result_facets_dialog, "load_quality_snapshot", delayed)
    table = ResultTable()
    dialog = table.open_quality_facets(db, run_id="requested")
    try:
        dialog.load_button.click()
        _wait(entered.is_set)
        table.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not stopped.is_set()
    finally:
        release.set()
        _wait(stopped.is_set)
    assert observed == [True]

@pytest.mark.parametrize("retry_id", ["requested", "empty"])
def test_cancel_in_place_and_ignore_late_completion_during_retry(db, monkeypatch, retry_id) -> None:
    first_started, send_stale, stale_sent, old_cancelled = (Event() for _ in range(4))
    retry_started, finish_retry = Event(), Event()

    def controlled_run(job):
        if not first_started.is_set():
            first_started.set()
            if send_stale.wait(4):
                if job.cancelled.is_set():
                    old_cancelled.set()
                # Simulate completion already in flight at the time of cancel.
                stale = QualitySnapshot(job.run_id, "row_budget", None)
                job.signals.completed.emit(job.cancelled, stale)
                stale_sent.set()
        else:
            retry_started.set()
            if finish_retry.wait(4):
                snapshot = load_quality_snapshot(job.database, job.run_id, cancelled=job.cancelled.is_set)
                job.signals.completed.emit(job.cancelled, snapshot)

    monkeypatch.setattr(result_facets_dialog._FacetJob, "run", controlled_run)
    dialog = ResultFacetsDialog(db, run_id="requested")
    try:
        dialog.open()
        assert not dialog.cancel_button.isEnabled()
        dialog.load_button.click()
        _wait(first_started.is_set)
        assert dialog.cancel_button.isEnabled()
        dialog.cancel_button.click()
        assert dialog.isVisible() and dialog.run_edit.isEnabled()
        assert dialog.load_button.isEnabled() and not dialog.cancel_button.isEnabled()
        assert "已取消" in dialog.summary.text()
        assert not dialog.status_filter.isEnabled()

        dialog.run_edit.setText(retry_id)
        dialog.load_button.click()
        loading_summary = dialog.summary.text()
        send_stale.set()
        _wait(stale_sent.is_set)
        _wait(retry_started.is_set)
        QCoreApplication.sendPostedEvents(dialog, QEvent.Type.MetaCall)
        assert old_cancelled.is_set()
        assert dialog.summary.text() == loading_summary
        assert not dialog.load_button.isEnabled() and dialog.cancel_button.isEnabled()

        finish_retry.set()
        _wait(dialog.status_filter.isEnabled)
        assert retry_id in dialog.summary.text()
        count = 103 if retry_id == "requested" else 0
        assert f"共 {count} 条" in dialog.summary.text()
        assert not dialog.cancel_button.isEnabled()
    finally:
        send_stale.set()
        finish_retry.set()
        dialog.close()


def test_schema_null_id_is_unavailable_not_an_empty_run(db: Path) -> None:
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("INSERT INTO records VALUES(NULL,'empty','fp','local:fixture','demo','{}','{}','now')")
    dialog = ResultFacetsDialog(db, run_id="empty")
    try:
        dialog.load_button.click()
        _wait(dialog.load_button.isEnabled)
        assert "未计算" in dialog.summary.text() and "记录缺少 ID" in dialog.summary.text()
        assert dialog.table.rowCount() == 0 and not dialog.status_filter.isEnabled()
    finally:
        dialog.close()
