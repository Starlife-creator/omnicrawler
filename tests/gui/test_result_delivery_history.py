"""Result selections must survive real Qt navigation, refresh and queued completions."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QCoreApplication, QEvent, QSettings, Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from omnicrawler.gui import settings
from omnicrawler.gui.main import MainWindow
from omnicrawler.gui.navigation import NavKey
from omnicrawler.gui.views.result_facets_dialog import ResultFacetsDialog
from omnicrawler.state.schema import SCHEMA


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.AppSettings, "_instance", None)
    monkeypatch.setattr(settings, "make_qsettings", lambda *_: QSettings(
        str(tmp_path / "settings.ini"), QSettings.Format.IniFormat,
    ))
    settings.AppSettings.instance().project_root = str(tmp_path)
    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda _self: None)
    app = QApplication.instance() or QApplication([])
    win = MainWindow()
    yield win
    # Only this test's scratch draft may be discarded. Keep the real close guard.
    def discard(_parent, title, *_):
        assert title == "未保存的任务修改"
        return QMessageBox.StandardButton.Discard
    monkeypatch.setattr(QMessageBox, "question", discard)
    _wait(lambda: not any(thread.isRunning() for thread in win._background_threads()))
    assert win.close()
    win.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _wait(condition):
    deadline = monotonic() + 5
    while not condition():
        assert monotonic() < deadline
        QApplication.processEvents()
        sleep(0.005)


def _output(workspace: Path, run_id: str, fmt: str) -> Path:
    output = workspace / "output"
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"records.{fmt}"
    path.write_text("title\nA only\n" if fmt == "csv" else '{"title":"B only"}\n', encoding="utf-8")
    export = {"run_id": run_id, "files": {fmt: str(path)}}
    (output / "pipeline_summary.json").write_text(json.dumps({"run_id": run_id, "export": export}), encoding="utf-8")
    return path


@pytest.mark.parametrize("reuse_workspace", [False, True])
def test_csv_to_jsonl_clears_old_rows_chart_files_and_queued_results(window, tmp_path, reuse_workspace):
    wa = tmp_path / "a"
    wb = wa if reuse_workspace else tmp_path / "b"
    csv = _output(wa, "run-a", "csv")
    (wa / "artifacts").mkdir()
    (wa / "artifacts" / "A-only.txt").write_text("A", encoding="utf-8")
    window._auto_load_results(wa)
    table, chart, files = window._result_table, window._chart_view, window._file_list
    _wait(lambda: table._model.total_rows == 1 and chart._worker is None)
    assert table._model.page_rows == [["A only"]]
    assert files._list.item(0).text() == "A-only.txt"
    table._table.setCurrentIndex(table._proxy.index(0, 0))
    # Both workers finish A, but their completions have not yet reached the GUI.
    table.refresh()
    assert table._model._index_worker.wait(5000) and chart._worker.wait(5000)
    jsonl = _output(wb, "run-b", "jsonl")
    window._task_runner.delivery_run_id = "run-b"
    window._auto_load_results(wb, wb / "downloads")
    assert csv.is_file(), "a stale CSV must physically remain for this regression"
    QApplication.processEvents()
    assert table.current_path is chart.current_path is None
    assert table._model.rowCount() == table._model.columnCount() == 0
    assert not table._evidence.toPlainText() and not table._open_evidence_btn.isEnabled()
    assert chart.isHidden() and files._list.count() == 0 and files._directory is None
    assert "JSONL" in table._info_label.text() and str(jsonl) in table._info_label.text()
    table.refresh()
    assert table.current_path is None


def test_both_history_buttons_request_exact_run_and_never_preview_shared_csv(window, tmp_path):
    ws = tmp_path / "shared"
    _output(ws, "run-b", "csv")  # A and B share the mutable filename; only B owns it now.
    with closing(sqlite3.connect(ws / "state.sqlite3")) as con, con:
        con.executescript(SCHEMA)
        for rid in ("run-a", "run-b"):
            con.execute("INSERT INTO runs(run_id,project_name,config_path,started_at,status) "
                        "VALUES(?,'p','x','now','succeeded')", (rid,))
            con.execute("INSERT INTO records VALUES(?,?,'fp','local:fixture','demo','{}','{}','now')",
                        (f"only-{rid}", rid))
    history = window._task_history
    for rid in ("run-a", "run-b"):
        history.add_record("same-task", rid, "dummy.yaml", str(ws),
                           status="succeeded", history_run_id="session-" + rid, run_id=rid)
    # The selected old row, not the most recent workspace export, supplies the ID.
    item = next(history._list.item(i) for i in range(2)
                if history._list.item(i).data(Qt.ItemDataRole.UserRole)["run_id"] == "run-a")
    history._list.setCurrentItem(item)
    next(b for b in history.findChildren(QPushButton) if b.text() == "查看结果").click()
    table = window._result_table
    assert window._nav.currentRow() == window._nav_row_by_key[NavKey.RESULTS]
    assert table.current_path is None and "run-a" in table._info_label.text() and "run-b" in table._info_label.text()
    # B finishing in the background must not replace what the user is now reading.
    window._task_runner.delivery_run_id = "run-b"
    window._auto_load_results(ws, ws / "downloads")
    assert table.current_path is None and table._scope_run_id == "run-a"
    table._quality_facets_button.click()
    dialog = table.findChild(ResultFacetsDialog)
    assert dialog is not None and dialog.run_edit.text() == "run-a"
    dialog.load_button.click()
    _wait(lambda: dialog.table.rowCount() == 1)
    assert dialog.table.item(0, 0).text() == "only-run-a"
    dialog.close()
    # Go through real home navigation (which used to silently reload the editor workspace).
    window._nav.setCurrentRow(window._nav_row_by_key[NavKey.HOME])
    window._home.set_recent_tasks([{"workspace": str(ws), "run_id": "run-b"}])
    card = window._home._recent_tasks_layout.itemAt(0).widget()
    next(b for b in card.findChildren(QPushButton) if b.text() == "查看结果").click()
    assert "run-b" in table._info_label.text() and "CSV" in table._info_label.text()
    assert table.current_path is None and window._chart_view.current_path is None
    window._home.set_recent_tasks([{"workspace": str(ws), "history_run_id": "not-a-pipeline-id"}])
    card = window._home._recent_tasks_layout.itemAt(0).widget()
    next(b for b in card.findChildren(QPushButton) if b.text() == "查看结果").click()
    assert "无法确认" in table._info_label.text() and table._scope_run_id is None


def test_worker_terminal_id_is_persisted_only_to_its_own_session(window, tmp_path, monkeypatch):
    ws = tmp_path / "shared"
    _output(ws, "actual-worker-run", "jsonl")
    runner, history = window._task_runner, window._task_history
    task_id = window._config.task_id
    for key in ("session-a", "session-b"):
        history.add_record(task_id, "p", "dummy.yaml", str(ws), history_run_id=key)
    window._settings.auto_open_result = window._settings.markdown_export_enabled = window._settings.sound_enabled = False
    monkeypatch.setattr(runner._backend, "session", SimpleNamespace(session_id="session-a", workspace=str(ws)))
    monkeypatch.setattr(runner._backend, "status", lambda: {"status": "succeeded", "run_id": "actual-worker-run"})
    window._run_delegate._capture_delivery(ws)
    runner._poll()  # Real worker adapter, Qt state signal, persisted record, and delivery lookup.
    saved = {row["history_run_id"]: row for row in map(json.loads, history.history_path.read_text("utf-8").splitlines())}
    assert saved["session-a"]["run_id"] == "actual-worker-run" and saved["session-a"]["status"] == "succeeded"
    assert "run_id" not in saved["session-b"] and saved["session-b"]["status"] == "running"
    assert "JSONL" in window._result_table._info_label.text()


def test_workspace_edit_clears_result_without_bypassing_unsaved_draft_guard(window, tmp_path, monkeypatch):
    ws = tmp_path / "csv"
    _output(ws, "run-a", "csv")
    window._auto_load_results(ws)
    _wait(lambda: window._result_table._model.total_rows and window._chart_view._worker is None)
    window._config.workspace = str(tmp_path / "new-workspace")
    window._on_workspace_changed()
    assert window._result_table.current_path is None
    assert window._chart_view.current_path is None
    assert window._config_delegate.has_unsaved_changes()
    prompts = []
    def cancel(_parent, title, *_):
        prompts.append(title)
        return QMessageBox.StandardButton.Cancel
    monkeypatch.setattr(QMessageBox, "question", cancel)
    assert not window.close() and prompts == ["未保存的任务修改"]
    assert window._config.workspace == str(tmp_path / "new-workspace")


def test_conflicting_or_unreadable_receipts_never_resurrect_shared_csv(window, tmp_path):
    ws = tmp_path / "shared"
    csv = _output(ws, "run-a", "csv")
    export = ws / "output" / "summary.json"
    window._task_runner.delivery_run_id = "run-a"
    for data in (json.dumps({"run_id": "later-export", "files": {"csv": str(csv)}}), "{"):
        export.write_text(data, encoding="utf-8")
        window._auto_load_results(ws, ws / "downloads")
        assert window._result_table.current_path is None
        assert "无法核实" in window._result_table._info_label.text()
