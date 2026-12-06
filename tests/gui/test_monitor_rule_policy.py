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

    from omnicrawler.gui.views.change_monitor import _view, _CheckWorker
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
        for key in ("policy", "method", "allowed", "global", "idle"):
            event = ChangeEvent(key, key, "https://example.invalid", datetime.now(UTC), "before", "after",
                                event_id=key, notification_eligible=key != "policy",
                                notification_reason="cooldown" if key == "policy" else "")
            view._rules_data.append({"rule_id": key, "notify_methods": [] if key == "method" else ["desktop"]})
            store.save(key, {}, event.to_dict(), pending=key != "idle", targets=["fixture-target"])
            events.append(event)
        worker.checked.emit(events[:3])
        assert len(notices) == 1 and [event["event_id"] for event in details] == ["allowed"]
        view._notify_desktop_cb.setChecked(False)
        worker.checked.emit(events[3:4])
        assert len(notices) == len(details) == 1
        for key in ("policy", "method", "global", "idle"):
            view._open_historical_event(key, key)
            assert details[-1]["event_id"] == key
        receipts = {(r["event_id"], r["target_id"]): r for r in store.report()}
        assert [receipts[(key, "desktop")]["status"] for key in ("policy", "method", "global", "idle")] == ["suppressed"] * 4
        assert receipts[("idle", "desktop")]["error"] == "desktop_not_requested"
        assert receipts[("method", "fixture-target")]["status"] == "pending"
        assert len(notices) == 1
    finally:
        view.close()
        app.processEvents()
