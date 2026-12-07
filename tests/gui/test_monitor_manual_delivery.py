"""A single-row check is not a complete inventory of webhook targets."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from omnicrawler.gui.views.change_monitor import ChangeMonitorView
from omnicrawler.scheduling import change_detector, monitor_store, webhook
from omnicrawler.scheduling.change_detector import ChangeEvent, MonitorRule
from omnicrawler.scheduling.monitor_store import MonitorStore


def test_single_row_only_reconciles_selected_webhooks(tmp_path, monkeypatch, qapp):
    monkeypatch.setattr(change_detector, "default_monitor_dir", lambda: tmp_path)
    monkeypatch.setattr(monitor_store, "time", SimpleNamespace(time=lambda: 1000.0))
    fetcher, receiver = MagicMock(), MagicMock()
    fetcher.fetch.return_value = SimpleNamespace(status=200, headers={}, body=b"fixture")
    response = receiver.return_value.__enter__.return_value
    response.status, response.read.return_value = 204, b""
    monkeypatch.setattr(webhook, "build_safe_opener", lambda *a, **kw: SimpleNamespace(open=receiver))
    store = MonitorStore(tmp_path)
    selected, other, deleted = [
        MonitorRule(f"https://page.invalid/{key}", rule_id=key, webhook_url=f"https://hook.invalid/{key}")
        for key in ("selected", "other", "deleted")
    ]
    selected_target, other_target, deleted_target = map(webhook.webhook_target_id, [selected, other, deleted])

    def enqueue(rule, event_id, targets):
        event = ChangeEvent(rule.rule_id, rule.name, rule.url, datetime.now(UTC), "old", "new", event_id=event_id)
        store.save(rule.rule_id, {}, event.to_dict(), pending=False, targets=targets)

    def receipts():
        return {(r["event_id"], r["target_id"]): r for r in store.report() if r["target_id"] != "desktop"}

    enqueue(selected, "s", [selected_target, "previous-target"])
    for event_id in ("o-pending", "o-retry", "o-sending", "o-failed"):
        enqueue(other, event_id, [other_target])
    token = store.claim("o-retry", target_id=other_target)
    assert token
    store.fail("o-retry", target_id=other_target, lease_token=token, delay=300)
    assert store.claim("o-sending", target_id=other_target)
    token = store.claim("o-failed", target_id=other_target)
    assert token
    store.fail("o-failed", target_id=other_target, lease_token=token, permanent=True)
    enqueue(deleted, "d", [deleted_target])
    before = receipts()

    view = ChangeMonitorView(fetcher=fetcher)
    view._rules_data = [selected.to_dict(), other.to_dict()]

    def finish():
        assert view._worker is not None and view._worker.wait(5000)
        qapp.processEvents()
        assert view._worker is None

    try:
        view._check_single(selected.rule_id)
        finish()
        assert [call.args[0].url for call in fetcher.fetch.call_args_list] == [selected.url]
        assert [call.args[0].full_url for call in receiver.call_args_list] == [selected.webhook_url]
        rows = receipts()
        assert rows[("s", selected_target)]["status"] == "submitted"
        assert rows[("s", "previous-target")]["status"] == "cancelled"
        for key in before:
            if key[0] != "s":
                assert rows[key] == before[key]

        # The selected rule remains in scope even when it has no active target.
        view._rules_data[0]["enabled"] = False
        enqueue(selected, "s-disabled", [selected_target])
        view._check_single(selected.rule_id)
        finish()
        assert receipts()[("s-disabled", selected_target)]["status"] == "cancelled"

        # A complete check still delivers other due notifications and revokes deleted rules.
        view._check_all()
        finish()
        assert [call.args[0].full_url for call in receiver.call_args_list] == [selected.webhook_url, other.webhook_url]
        rows = receipts()
        assert rows[("o-pending", other_target)]["status"] == "submitted"
        assert rows[("o-retry", other_target)] == before[("o-retry", other_target)]
        assert rows[("o-sending", other_target)] == before[("o-sending", other_target)]
        assert rows[("o-failed", other_target)] == before[("o-failed", other_target)]
        assert rows[("d", deleted_target)]["status"] == "cancelled"
    finally:
        view.close()
