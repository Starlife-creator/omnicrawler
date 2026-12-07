import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from omnicrawler.gui.views.change_monitor import NewRuleDialog


def test_extended_rule_fields_round_trip_without_losing_legacy_values():
    app = QApplication.instance() or QApplication([])
    rule = {"name": "price", "url": "https://example.org", "rule_id": "one",
            "consecutive_checks": 3, "cooldown_seconds": 60, "minimum_relative_change": 0.1,
            "minimum_absolute_change": 2, "ignored_selectors": [".clock", ".banner"],
            "webhook_url": "https://example.org/hook", "webhook_token_ref": "secret://HOOK_TOKEN"}
    dialog = NewRuleDialog(rule_data=rule)
    saved = dialog.get_rule_data()
    for key, value in rule.items():
        assert saved[key] == value
    dialog.close()
    app.processEvents()


def test_suppressed_changes_are_quiet_but_openable_from_history(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from omnicrawler.gui.views.change_monitor import _CheckWorker, _view
    from omnicrawler.scheduling.change_detector import ChangeEvent
    from omnicrawler.scheduling.monitor_store import MonitorStore

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(_view, "default_monitor_dir", lambda: tmp_path)
    view = _view.ChangeMonitorView()
    store = MonitorStore(tmp_path)
    worker = _CheckWorker([], view)
    view._worker = worker
    worker.checked.connect(view._on_check_finished)
    details, notices = [], []
    monkeypatch.setattr(view, "_show_event_detail", details.append)
    view.desktop_notify.connect(lambda title, message: notices.append(title))
    try:
        events = []
        for scenario in ("policy", "method", "allowed", "global", "idle"):
            event = ChangeEvent(
                scenario, scenario, "https://example.invalid", datetime.now(UTC), "before", "after",
                event_id=scenario,
                notification_eligible=scenario != "policy",
                notification_reason="cooldown" if scenario == "policy" else "",
            )
            view._rules_data.append({"rule_id": scenario, "notify_methods": [] if scenario == "method" else ["desktop"]})
            store.save(scenario, {}, event.to_dict(), pending=scenario != "idle", targets=["fixture-target"])
            events.append(event)
        worker.checked.emit(events[:3])
        assert len(notices) == 1 and [event["event_id"] for event in details] == ["allowed"]
        view._notify_desktop_cb.setChecked(False)
        worker.checked.emit(events[3:4])
        assert len(notices) == len(details) == 1
        for scenario in ("policy", "method", "global", "idle"):
            view._open_historical_event(scenario, scenario)
            assert details[-1]["event_id"] == scenario
        receipts = {(r["event_id"], r["target_id"]): r for r in store.report()}
        assert [receipts[(scenario, "desktop")]["status"] for scenario in ("policy", "method", "global", "idle")] == ["suppressed"] * 4
        assert receipts[("idle", "desktop")]["error"] == "desktop_not_requested"
        assert receipts[("method", "fixture-target")]["status"] == "pending"
        assert len(notices) == 1
    finally:
        view.close()
        app.processEvents()


def test_only_manual_retry_claims_desktop_receipt_during_backoff(tmp_path, monkeypatch, qapp):
    from datetime import UTC, datetime

    from omnicrawler.gui.views.change_monitor import _CheckWorker, _view
    from omnicrawler.scheduling.change_detector import ChangeEvent
    from omnicrawler.scheduling.monitor_store import MonitorStore

    monkeypatch.setattr(_view, "default_monitor_dir", lambda: tmp_path)
    store = MonitorStore(tmp_path)
    view = _view.ChangeMonitorView()
    view._rules_data = [{"rule_id": "r", "notify_methods": ["desktop"]}]
    event = ChangeEvent("r", "r", "https://example.invalid", datetime.now(UTC), "before", "after")
    store.save("r", {}, event.to_dict())
    lease = store.claim(event.event_id)
    assert lease
    store.fail(event.event_id, lease_token=lease, delay=300)
    notices = []
    view.desktop_notify.connect(lambda title, message: notices.append(title))
    monkeypatch.setattr(view, "_show_event_detail", lambda _: None)
    try:
        for mode, status in (("check", "retrying"), ("retry", "submitted")):
            worker = _CheckWorker([], view, mode=mode)
            view._worker = worker
            worker.checked.connect(view._on_check_finished)
            worker.checked.emit([event])
            assert store.report()[0]["status"] == status
        assert len(notices) == 1
    finally:
        view.close()
        qapp.processEvents()
