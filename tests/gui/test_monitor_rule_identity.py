"""The desktop row, the durable rule and each fresh worker refer to the same monitor."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtGui import QContextMenuEvent
from PySide6.QtWidgets import QMenu

from omnicrawler.gui import settings as settings_module
from omnicrawler.gui.i18n import _
from omnicrawler.gui.views.change_monitor import ChangeMonitorView, NewRuleDialog, _view
from omnicrawler.scheduling import change_detector
from omnicrawler.scheduling.monitor_store import MonitorStore


@pytest.fixture
def settings_ini(tmp_path, monkeypatch):
    def ini(*_args):
        return QSettings(str(tmp_path / "monitor.ini"), QSettings.Format.IniFormat)

    monkeypatch.setattr(settings_module, "make_qsettings", ini)
    return settings_module.AppSettings()


def test_new_rule_keeps_one_baseline_across_desktop_restart(qapp, settings_ini, tmp_path, monkeypatch):
    def fill_and_accept(dialog):
        dialog._url_edit.setText("https://fixture.invalid/item")
        dialog._name_edit.setText("price")
        dialog._notify_desktop.setChecked(False)
        dialog._validate_and_accept()
        return dialog.result()

    def run_due_check(view):
        view._check_all()
        worker = view._worker
        assert worker is not None and worker.wait(5000)
        qapp.processEvents()
        assert view._worker is None

    monkeypatch.setattr(NewRuleDialog, "exec", fill_and_accept)
    monkeypatch.setattr(_view.ToastManager.instance(), "success", lambda *args: None)
    directory = tmp_path / "monitor"
    monkeypatch.setattr(change_detector, "default_monitor_dir", lambda: directory)
    monkeypatch.setattr(_view, "default_monitor_dir", lambda: directory)
    clock = Mock(wraps=datetime)
    now = datetime.now(UTC)
    clock.now.return_value = now - timedelta(hours=2)
    monkeypatch.setattr(change_detector, "datetime", clock)
    fetcher = Mock(egress=object())
    fetcher.fetch.side_effect = [SimpleNamespace(status=200, headers={}, body=data) for data in (b"100", b"80")]

    first = ChangeMonitorView(settings_ini, fetcher=fetcher)
    try:
        first._new_rule()
        rule_id = first._rules_data[0].get("rule_id")
        assert rule_id, "The saved GUI definition needs its ID before a worker snapshots it"
        assert first._rule_list.item(0).data(Qt.ItemDataRole.UserRole) == rule_id
        run_due_check(first)
        assert first._last_check_report[rule_id]["status"] == "baseline"
        assert first._rules_data[0]["last_checked"] == clock.now.return_value.isoformat()
        settings_ini._settings.sync()
    finally:
        first.close()

    clock.now.return_value = now
    reopened = ChangeMonitorView(settings_module.AppSettings(), fetcher=fetcher)
    try:
        assert reopened._rules_data[0]["rule_id"] == rule_id
        run_due_check(reopened)
        assert reopened._last_check_report[rule_id]["status"] == "changed"
        assert reopened._rules_data[0]["last_checked"] == now.isoformat()
        assert fetcher.fetch.call_count == 2
        store = MonitorStore(directory)
        assert set(store.baselines()) == {rule_id}
        assert [obs["content"] for obs in store.observation_report(rule_id)] == ["80", "100"]
        assert [row["status"] for row in store.report()] == ["suppressed"]
    finally:
        reopened.close()


def test_existing_idless_rows_repaired_once_and_context_action_targets_only_selected(qapp, settings_ini, monkeypatch):
    common = {"name": "same", "url": "https://fixture.invalid/item", "selector": ".price"}
    rules = [dict(common), {**common, "rule_id": ""}, {**common, "rule_id": "existing", "enabled": False}]
    settings_ini.set_value("monitor/rules", rules)
    view = ChangeMonitorView(settings_ini)
    try:
        view.show()
        qapp.processEvents()
        ids = [rule.get("rule_id") for rule in view._rules_data]
        assert all(ids) and len(set(ids)) == 3
        settings_ini._settings.sync()
        assert settings_module.AppSettings().value("monitor/rules", [], list) == [
            {**common, "rule_id": ids[0]}, {**common, "rule_id": ids[1]}, rules[2],
        ]
        assert [{k: v for k, v in r.items() if k != "rule_id"} for r in view._rules_data[:2]] == [common, common]
        row = view._rule_list.item(1)
        assert row.data(Qt.ItemDataRole.UserRole) == ids[1]
        position = view._rule_list.visualItemRect(row).center()
        viewport = view._rule_list.viewport()

        def choose_disable():
            menu = view.findChild(QMenu)
            if menu is not None:
                try:
                    next(action for action in menu.actions() if action.text() == _("禁用")).trigger()
                finally:
                    menu.close()

        QTimer.singleShot(0, view, choose_disable)
        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse, position, viewport.mapToGlobal(position))
        qapp.sendEvent(viewport, event)
        assert [r.get("enabled", True) for r in view._rules_data] == [True, False, False]
        settings_ini._settings.sync()
    finally:
        view.close()

    restored = settings_module.AppSettings()
    saved = restored.value("monitor/rules", [], list)
    assert [r["rule_id"] for r in saved] == ids
    writes = Mock(wraps=restored.set_value)
    monkeypatch.setattr(restored, "set_value", writes)
    reopened = ChangeMonitorView(restored)
    try:
        assert reopened._rules_data == saved
        writes.assert_not_called()
    finally:
        reopened.close()


def test_incomplete_poll_does_not_retry_early_on_timer_or_after_restart(qapp, settings_ini, tmp_path, monkeypatch):
    directory = tmp_path / "monitor"
    monkeypatch.setattr(change_detector, "default_monitor_dir", lambda: directory)
    monkeypatch.setattr(_view, "default_monitor_dir", lambda: directory)
    now = datetime.now(UTC)
    elapsed = 0

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now + timedelta(seconds=elapsed)

    monkeypatch.setattr(change_detector, "datetime", Clock)
    monkeypatch.setattr(_view, "datetime", Clock)
    source = "https://fixture.invalid/monitor"
    peer = "https://fixture.invalid/peer"
    fetcher = Mock(egress=object())
    fetcher.fetch.side_effect = [
        SimpleNamespace(status=304, headers={}, body=b""),
        SimpleNamespace(status=200, headers={}, body=b"peer"),
        SimpleNamespace(status=200, headers={}, body=b"confirmed"),
    ]

    def finish(view):
        worker = view._worker
        assert worker is not None and worker.wait(5000)
        qapp.processEvents()
        assert view._worker is None

    settings_ini.set_value("monitor/rules", [
        change_detector.MonitorRule(rule_id="r", url=source, check_interval=3600).to_dict(),
    ])
    first = ChangeMonitorView(settings_ini, fetcher=fetcher)
    try:
        first._periodic_check()
        finish(first)
        assert first._last_check_report["r"]["status"] == "failed"
        assert first._rules_data[0]["last_checked"] is None
        assert not MonitorStore(directory).baselines()
        settings_ini._settings.sync()
    finally:
        first.close()

    elapsed = 30
    reopened = ChangeMonitorView(settings_module.AppSettings(), fetcher=fetcher)
    try:
        assert reopened._rules_data[0]["last_checked"] is None
        reopened._delivery_action("retry")  # Empty outbox: no new observation or delivery.
        finish(reopened)
        reopened._periodic_check()
        assert reopened._worker is None
        reopened._rules_data.append(change_detector.MonitorRule(rule_id="peer", url=peer).to_dict())
        reopened._periodic_check()
        finish(reopened)
        assert reopened._last_check_report["r"]["status"] == "not_due"
        assert set(MonitorStore(directory).baselines()) == {"peer"}
        elapsed = 3599
        reopened._periodic_check()
        assert reopened._worker is None
        elapsed = 3600
        reopened._periodic_check()
        finish(reopened)
        assert reopened._last_check_report["r"]["status"] == "baseline"
        assert reopened._rules_data[0]["last_checked"] == (now + timedelta(hours=1)).isoformat()
        assert [call.args[0].url for call in fetcher.fetch.call_args_list] == [source, peer, source]
    finally:
        reopened.shutdown()
        reopened.close()
