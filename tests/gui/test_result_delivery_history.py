"""Result selections must survive real Qt navigation, refresh and queued completions."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")
from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QPoint, QPointF, QSettings, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from omnicrawler.gui import settings
from omnicrawler.gui.core.workers import JsonlSearchWorker
from omnicrawler.gui.main import MainWindow
from omnicrawler.gui.navigation import NavKey
from omnicrawler.gui.views.professional_review import EvidenceView
from omnicrawler.gui.views.result_facets_dialog import ResultFacetsDialog
from omnicrawler.gui.views.result_table import ROWS_PER_PAGE
from omnicrawler.state.capsule_store import Capsule, CapsuleStore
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
    monkeypatch.setattr(QMessageBox, "question", _discard_test_draft)
    _wait(lambda: not any(thread.isRunning() for thread in win._background_threads()))
    assert win.close()
    win.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _discard_test_draft(_parent, title, *_):
    assert title == "未保存的任务修改"
    return QMessageBox.StandardButton.Discard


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


def _open_evidence_csv(window, tmp_path):
    csv = tmp_path / "records.csv"
    padding = "".join(f"p{i},padding\n" for i in range(ROWS_PER_PAGE - 3))
    csv.write_text("record_id,title\nA,first row\nB,second row\n,no id\n"
                   + padding + "C,next page\n", encoding="utf-8")
    with csv.with_suffix(".jsonl").open("w", encoding="utf-8") as handle:
        for key in ("A", "B", "C"):
            handle.write(json.dumps({"record_id": key, "data": {"note": "proof-" + key}}) + "\n")
    window._result_delivery.open_file(csv)
    table = window._result_table
    _wait(lambda: table._model.has_index and window._chart_view._worker is None)
    assert window._nav.currentRow() == window._nav_row_by_key[NavKey.RESULTS]
    return table


def _capsule(workspace: Path, run: str, proof: str) -> Path:
    return CapsuleStore(workspace / "capsules").append(
        run, Capsule(run_id=run, action_type="extract_field", action_name="title", output={"value": proof}),
    )


def test_capsule_run_picker_changes_the_log_not_just_the_label(qapp, tmp_path):
    older = _capsule(tmp_path, "a-first", "older proof")
    _capsule(tmp_path, "z-other", "different proof")
    view = EvidenceView(workspace=tmp_path)
    view.show_record({"record_id": "r", "run_id": "z-other", "data": {}})
    view.show()
    picker, table = view._cap_run_combo, view._cap_table
    view._btn_cap_refresh.click()
    assert picker.currentData() == "z-other" and table.item(0, 3).text() == "different proof"
    QTest.keyClick(picker, Qt.Key.Key_End)
    assert picker.currentData() == "a-first" and table.item(0, 3).text() == "older proof"
    _capsule(tmp_path, "zz-new", "new proof")
    view._btn_cap_refresh.click()
    assert picker.currentData() == "a-first" and table.item(0, 3).text() == "older proof"
    older.rename(older.with_suffix(".archived"))
    view._btn_cap_refresh.click()
    assert picker.currentIndex() == -1 and table.rowCount() == 0
    # Neither another run nor a filename guessed to be newest represents this record.
    view._btn_cap_refresh.click()
    assert picker.currentIndex() == -1 and table.rowCount() == 0
    view.show_record({"record_id": "legacy-no-run", "data": {}})
    view._btn_cap_refresh.click()
    assert picker.currentIndex() == -1 and table.rowCount() == 0
    view.show_record({"record_id": "next", "run_id": "b-late", "data": {}})
    _capsule(tmp_path, "b-late", "newly available proof")
    view._btn_cap_refresh.click()
    assert picker.currentData() == "b-late" and table.item(0, 3).text() == "newly available proof"
    view.close()


def _select_delivery_row(window, workspace):
    window._auto_load_results(workspace)
    table = window._result_table
    _wait(lambda: table._model.has_index and window._chart_view._worker is None)
    table._table.setCurrentIndex(table._proxy.index(0, 0))
    _wait(lambda: not table._reading_evidence)
    table._open_evidence_btn.click()
    return table


def test_csv_only_receipt_does_not_reuse_a_leftover_jsonl(window, tmp_path):
    csv = _output(tmp_path, "current", "csv")
    csv.write_text("record_id,title\nr,current\n", encoding="utf-8")
    # Even the same run may be re-exported without JSONL; a previous export is not authority.
    csv.with_suffix(".jsonl").write_text(
        '{"record_id":"r","run_id":"current","data":{"title":"old-export"}}\n', encoding="utf-8",
    )
    table = _select_delivery_row(window, tmp_path)
    assert not table._open_evidence_btn.isEnabled()
    assert window._evidence_view._raw_record is None
    assert "old-export" not in table._evidence.toPlainText()
    assert "JSONL" in table._evidence.toPlainText()


def test_drill_down_uses_receipt_filename_and_owner_not_first_matching_id(window, tmp_path):
    csv = _output(tmp_path, "current", "csv")
    csv.write_text("record_id,title\nr,current\n", encoding="utf-8")
    csv.with_suffix(".jsonl").write_text(
        '{"record_id":"r","run_id":"current","data":{"title":"stale-default"}}\n', encoding="utf-8",
    )
    jsonl = csv.with_name("declared.jsonl")
    expected = {"record_id": "r", "run_id": "current", "data": {"title": "current"}}
    jsonl.write_text('{"record_id":"r","run_id":"other","data":{"title":"wrong-run"}}\n'
                     + json.dumps(expected) + "\n", encoding="utf-8")
    export = {"run_id": "current", "files": {"csv": csv.name, "jsonl": jsonl.name}}
    (csv.parent / "pipeline_summary.json").write_text(
        json.dumps({"run_id": "current", "export": export}), encoding="utf-8",
    )
    table = _select_delivery_row(window, tmp_path)
    assert table._open_evidence_btn.isEnabled()
    assert window._nav.currentRow() == window._nav_row_by_key[NavKey.EVIDENCE]
    assert window._evidence_view._raw_record == expected
    assert "未核实运行归属" not in table._evidence.toPlainText()


@pytest.mark.parametrize(("owner", "other_run"), [("current", "different"), ("current", None), (None, None)])
def test_declared_jsonl_cannot_open_a_different_or_unknown_run(window, tmp_path, owner, other_run):
    csv = _output(tmp_path, "current", "csv")
    csv.write_text("record_id,title\nr,current\n", encoding="utf-8")
    jsonl = csv.with_suffix(".jsonl")
    jsonl.write_text(json.dumps({"record_id": "r", "run_id": other_run, "data": {"title": "other"}}),
                     encoding="utf-8")
    export = {"run_id": owner, "files": {"csv": csv.name, "jsonl": jsonl.name}}
    (csv.parent / "pipeline_summary.json").write_text(
        json.dumps({"run_id": owner, "export": export}), encoding="utf-8",
    )
    table = _select_delivery_row(window, tmp_path)
    assert not table._open_evidence_btn.isEnabled()
    assert window._evidence_view._raw_record is None
    assert "other" not in table._evidence.toPlainText()


def test_click_field_reads_only_its_trace_and_preserves_null_and_missing(window, tmp_path):
    csv = _output(tmp_path, "one", "csv")
    csv.write_text("record_id,headline,notes,price\nr,Example,Plain,\n", encoding="utf-8")
    from omnicrawler.core.config import AppConfig
    from omnicrawler.core.models import CrawlRequest, FetchResult
    from omnicrawler.extraction.extractors import JSONProcessor
    from omnicrawler.quality.quality import assess_record

    source = "https://example.org/catalog"
    rules = {"headline": "$.title", "price": "$.amount", "when": "$.date"}
    config = AppConfig(tmp_path / "task.yaml", tmp_path, {"extract": {"fields": rules}}, tmp_path)
    response = FetchResult(CrawlRequest(source), source, 200, {"content-type": "application/json"},
                           b'{"title":"Example","amount":null}', 0)
    item = JSONProcessor(config).process(response).records[0]
    item.data["notes"] = "Plain"  # A downstream value with no field trace.
    item.evidence["_quality"] = assess_record(item, rules)
    record = {"record_id": "r", "run_id": "one", "source_url": item.source_url,
              "data": item.data, "evidence": item.evidence}
    jsonl = csv.with_suffix(".jsonl")
    jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
    export = {"run_id": "one", "files": {"csv": csv.name, "jsonl": jsonl.name}}
    (csv.parent / "pipeline_summary.json").write_text(
        json.dumps({"run_id": "one", "export": export}), encoding="utf-8",
    )

    window.show()
    _select_delivery_row(window, tmp_path)
    view = window._evidence_view
    fields = view._field_table
    _wait(lambda: fields.isVisible() and fields.rowCount() == 4)
    rows = {fields.item(i, 0).text(): i for i in range(fields.rowCount())}

    def click(name):
        cell = fields.item(rows[name], 0)
        fields.scrollToItem(cell)
        QTest.mouseClick(fields.viewport(), Qt.MouseButton.LeftButton, pos=fields.visualItemRect(cell).center())
        return view._evidence_text.toPlainText()

    card = click("headline")
    assert "字段轨迹" in card and "$.title" in card and source in card
    assert "$.amount" not in card and "未独立核验" in card
    QTest.keyClick(fields, Qt.Key.Key_Down)
    assert "仅行级" in view._evidence_text.toPlainText()
    assert "$.title" not in view._evidence_text.toPlainText()
    assert "$.amount" in click("price")
    assert fields.item(rows["price"], 1).text() == "null"
    assert "未提取" in click("when") and fields.item(rows["when"], 1).text() == "未提取"
    view._raw_btn.click()
    assert json.loads(view._evidence_text.toPlainText()) == record
    assert "$.title" in click("headline")
    view.show_record({"record_id": "another", "data": {"headline": "Changed"}})
    assert "$.title" not in view._evidence_text.toPlainText()
    assert "仅行级" in click("headline")


def test_evidence_follows_delivered_workspace_and_detached_csv_has_no_workspace(window, tmp_path):
    editor, delivered = tmp_path / "editor", tmp_path / "delivery"
    window._config.workspace = str(editor)
    window._on_workspace_changed()
    _capsule(editor, "same-run", "editor-only proof")
    _capsule(delivered, "same-run", "delivery-only proof")
    csv = _output(delivered, "same-run", "csv")
    csv.write_text("record_id,title\nr,one\n", encoding="utf-8")
    jsonl = csv.with_suffix(".jsonl")
    record = {"record_id": "r", "run_id": "same-run", "data": {"title": "one"}}
    jsonl.write_text(json.dumps(record) + "\n", encoding="utf-8")
    export = {"run_id": "same-run", "files": {"csv": str(csv), "jsonl": str(jsonl)}}
    (csv.parent / "pipeline_summary.json").write_text(
        json.dumps({"run_id": "same-run", "export": export}), encoding="utf-8",
    )
    window._auto_load_results(delivered)
    table, detail = window._result_table, window._evidence_view

    def drill_down():
        _wait(lambda: table._model.has_index and window._chart_view._worker is None)
        table._table.setCurrentIndex(table._proxy.index(0, 0))
        _wait(lambda: table._open_evidence_btn.isEnabled())
        table._open_evidence_btn.click()
        assert window._nav.currentRow() == window._nav_row_by_key[NavKey.EVIDENCE]

    drill_down()
    detail._btn_cap_refresh.click()
    assert detail._cap_table.item(0, 3).text() == "delivery-only proof"

    # An explicitly opened file carries row evidence, not a binding to a project database/log.
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(csv))])
    args = (Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    for event in (QDragEnterEvent(QPoint(1, 1), *args), QDropEvent(QPointF(1, 1), *args)):
        QApplication.sendEvent(window, event)
        assert event.isAccepted()
    assert not detail._evidence_text.toPlainText()
    assert detail._cap_run_combo.count() == detail._cap_table.rowCount() == 0
    drill_down()
    assert detail._raw_record == record
    assert "未核实运行归属" in table._evidence.toPlainText()
    assert detail._capsule_box.isHidden() and not detail._reprocess_btn.isEnabled()
    detail._btn_cap_refresh.click()
    assert detail._cap_run_combo.count() == detail._cap_table.rowCount() == 0
    window._config.workspace = str(tmp_path / "another-workspace")
    window._on_workspace_changed()
    assert detail._raw_record is None and not detail._evidence_text.toPlainText()


@pytest.mark.parametrize("row", [0, 2], ids=["cached-record", "missing-id"])
def test_late_evidence_never_opens_the_wrong_record(window, tmp_path, row):
    table = _open_evidence_csv(window, tmp_path)
    table._table.setCurrentIndex(table._proxy.index(0, 0))
    _wait(lambda: table._open_evidence_btn.isEnabled() and table._evidence_worker is None)
    assert "proof-A" in table._evidence.toPlainText()

    # Finish the real JSONL lookup for B without delivering its queued result.
    table._table.setCurrentIndex(table._proxy.index(1, 0))
    assert table._evidence_worker.wait(5000)
    table._table.setCurrentIndex(table._proxy.index(row, 0))
    QApplication.processEvents()
    assert "proof-B" not in table._evidence.toPlainText()
    assert table._open_evidence_btn.isEnabled() == (row == 0)
    table._open_evidence_btn.click()
    if row == 0:
        assert "未核实运行归属" in table._evidence.toPlainText()  # Cache hits carry the same warning.
        assert window._nav.currentRow() == window._nav_row_by_key[NavKey.EVIDENCE]
        assert window._evidence_view._raw_record["record_id"] == "A"
    else:
        assert table.selected_row_dict() == {"record_id": "", "title": "no id"}
        assert window._nav.currentRow() == window._nav_row_by_key[NavKey.RESULTS]


@pytest.mark.parametrize("action", ["filter", "page"])
def test_removing_the_current_result_retires_all_its_review_actions(window, tmp_path, action):
    table = _open_evidence_csv(window, tmp_path)
    table._table.setCurrentIndex(table._proxy.index(0, 0))
    _wait(lambda: table._open_evidence_btn.isEnabled())
    if action == "filter":
        table._search.setText("matches nothing")
        assert table._proxy.rowCount() == 0
    else:
        table._next_btn.click()
        assert table._model.page_rows == [["C", "next page"]]
    assert not table._table.currentIndex().isValid()
    assert not table._evidence.toPlainText()
    assert not table._open_evidence_btn.isEnabled()
    assert not table._copy_cell_btn.isEnabled() and not table._copy_row_json_btn.isEnabled()
    assert table.copy_selected_row_json() == ""
    table._open_evidence_btn.click()
    assert window._nav.currentRow() == window._nav_row_by_key[NavKey.RESULTS]


@pytest.mark.parametrize("close", [False, True], ids=["latest-row", "close-window"])
def test_rapid_review_selection_coalesces_lookups_and_closing_discards_pending_work(
    window, tmp_path, monkeypatch, close,
):
    table = _open_evidence_csv(window, tmp_path)
    started, release = Event(), Event()
    lookups = []
    work = JsonlSearchWorker.work

    def hold_first(worker):
        lookups.append(worker._record_id)
        if worker._record_id == "A":
            started.set()
            assert release.wait(10)
        return work(worker)

    monkeypatch.setattr(JsonlSearchWorker, "work", hold_first)
    table._table.setCurrentIndex(table._proxy.index(0, 0))
    try:
        assert started.wait(5)
        table._table.setCurrentIndex(table._proxy.index(1, 0))  # B
        table._next_btn.click()
        table._table.setCurrentIndex(table._proxy.index(0, 0))  # C
        # No GUI wait for A, no thread for superseded B.
        assert len(table.findChildren(JsonlSearchWorker)) == 1
        if close:
            monkeypatch.setattr(QMessageBox, "question", _discard_test_draft)
            assert not window.close()  # Real close guard defers until A exits.
    finally:
        release.set()
    _wait(lambda: not table._reading_evidence)
    if close:
        _wait(lambda: not window._close_after_background_jobs)
        assert lookups == ["A"]
    else:
        assert lookups == ["A", "C"] and "proof-C" in table._evidence.toPlainText()
