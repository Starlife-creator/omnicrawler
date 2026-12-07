"""A stale candidate list is not permission to deliver again."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from omnicrawler.scheduling import monitor_store, webhook
from omnicrawler.scheduling.change_detector import ChangeDetector, ChangeEvent, MonitorRule
from omnicrawler.scheduling.monitor_store import MonitorStore


@pytest.mark.parametrize("kind", ["desktop", "webhook"])
@pytest.mark.parametrize("retry", ["when_due", "force_early", "permanent"])
def test_other_consumer_failure_is_rechecked_at_claim(tmp_path, monkeypatch, kind, retry):
    clock = [1000.0]
    monkeypatch.setattr(monitor_store, "time", SimpleNamespace(time=lambda: clock[0]))
    receiver = MagicMock()
    detector = ChangeDetector(tmp_path, on_notify=receiver)
    rule = MonitorRule("https://example.invalid/item", rule_id="r", webhook_url="https://example.invalid/events")
    detector.add_rule(rule)
    target = webhook.webhook_target_id(rule) if kind == "webhook" else ""
    event = ChangeEvent("r", "synthetic", rule.url, datetime.now(UTC), "before", "after", event_id="e")
    store, peer = detector._store, MonitorStore(tmp_path)
    peer.save("r", {}, event.to_dict(), targets=[target] if target else [])

    # Both transports are in-process fakes; the queue and both connections are real.
    if target:
        response = receiver.return_value.__enter__.return_value
        response.status, response.read.return_value = 204, b""
        monkeypatch.setattr(webhook, "build_safe_opener", lambda *a, **kw: SimpleNamespace(open=receiver))

    def dispatch(*, force=False):
        if target:
            webhook.dispatch_webhooks(store, [rule], MagicMock(), force=force)
        else:
            detector.retry_notifications(force=force)

    def receipt():
        return next(row for row in peer.report() if row["target_id"] == (target or "desktop"))

    pending = store.pending

    def other_consumer_finishes_before_claim(*args, **kwargs):
        rows = pending(*args, **kwargs)
        assert [row["event_id"] for row in rows] == ["e"]
        token = peer.claim("e", target_id=target)
        assert token
        peer.fail("e", target_id=target, lease_token=token, delay=120, permanent=retry == "permanent")
        return rows

    with monkeypatch.context() as m:
        m.setattr(store, "pending", other_consumer_finishes_before_claim)
        dispatch()
    receiver.assert_not_called()
    held = receipt()
    assert (held["status"], held["attempts"]) == ("failed" if retry == "permanent" else "retrying", 1)
    clock[0] = held["next_attempt"] - 1
    dispatch()
    receiver.assert_not_called()
    if retry != "force_early":
        clock[0] = held["next_attempt"]
    if retry == "permanent":  # Unlike a delayed receipt, this still needs an explicit retry.
        dispatch()
        receiver.assert_not_called()
    dispatch(force=retry != "when_due")
    receiver.assert_called_once()
    assert (receipt()["status"], receipt()["attempts"]) == ("submitted", 2)
    dispatch(force=True)
    receiver.assert_called_once()
