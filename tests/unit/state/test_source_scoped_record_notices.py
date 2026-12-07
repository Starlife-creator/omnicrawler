"""Record receipts follow the same page/explicit identity boundary as observations."""
import json
import uuid

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig, deep_merge
from omnicrawler.core.models import ExtractedRecord
from omnicrawler.core.utils import json_text
from omnicrawler.quality.semantic_changes import record_identity, semantic_hash
from omnicrawler.scheduling.monitor_store import MonitorStore
from omnicrawler.services.record_notifications import notification_binding, report
from omnicrawler.state import StateStore

NORTH = "https://example.test/north"
SOUTH = "https://example.test/south"


def task(tmp_path):
    return AppConfig(tmp_path / "task.yaml", tmp_path, deep_merge(DEFAULTS, {
        "project": {"name": "Prices", "task_id": "prices"},
        "updates": {"notifications": {"enabled": True, "webhook_url": "https://example.invalid/notice",
                                     "policy": {"fields": {"price": {"minimum_absolute_change": 5}}}}},
    }), tmp_path)


def product(source, price):
    return ExtractedRecord(source, "item", {"id": "A", "price": price})


@pytest.mark.parametrize("order", [(NORTH, SOUTH), (SOUTH, NORTH)])
def test_same_final_price_has_a_separate_receipt_and_policy_decision_per_page(tmp_path, order):
    config = task(tmp_path)
    notice = notification_binding(config)
    assert notice is not None
    path = config.workspace / "state.sqlite3"
    with StateStore(path) as state:
        first = state.start_run("Prices", "task.yaml", task_id="prices")
        state.track_semantic_changes(first, [product(NORTH, 11), product(SOUTH, 30)], notification=notice)
        second = state.start_run("Prices", "task.yaml", task_id="prices")
        records = [product(url, 10) for url in order]
        changes = state.track_semantic_changes(second, records, notification=notice)
        assert len(changes) == 2
        # Reobserving the same two pages in this cycle does not duplicate a receipt.
        assert not state.track_semantic_changes(second, records, notification=notice)

    receipts = report(config)["deliveries"]
    assert sorted((row["status"], row["suppression_reason"]) for row in receipts) == [
        ("pending", ""), ("suppressed", "below_absolute_threshold"),
    ]
    assert len({row["event_id"] for row in receipts}) == 2
    pending = MonitorStore(path, delivery_only=True).pending({notice["rule_id"]}, target=True)
    bodies = [json.loads(row["body_json"]) for row in pending]
    assert [(body["url"], body["details"]["before"]["price"]) for body in bodies] == [(SOUTH, 30)]


def test_explicit_identity_still_moves_between_pages_with_one_receipt(tmp_path):
    config = task(tmp_path)
    notice = notification_binding(config)
    with StateStore(config.workspace / "state.sqlite3") as state:
        first = state.start_run("Prices", "task.yaml", task_id="prices")
        state.track_semantic_changes(first, [product(NORTH, 30)], identity_fields=("id",), notification=notice)
        second = state.start_run("Prices", "task.yaml", task_id="prices")
        changes = state.track_semantic_changes(second, [product(SOUTH, 10), product(NORTH, 10)],
                                               identity_fields=("id",), notification=notice)
        assert len(changes) == 1
    receipts = report(config)["deliveries"]
    assert [row["status"] for row in receipts] == ["pending"]
    record = product(SOUTH, 10)
    expected_id = uuid.uuid5(uuid.NAMESPACE_URL, json_text([
        second, "id:prices", "", "item", record_identity(record.data, identity_fields=("id",)), semantic_hash(record.data),
    ])).hex
    assert receipts[0]["event_id"] == expected_id


def test_replay_retains_submitted_legacy_page_receipt_without_hiding_another_page(tmp_path):
    config = task(tmp_path)
    notice = notification_binding(config)
    path = config.workspace / "state.sqlite3"
    with StateStore(path) as state:
        first = state.start_run("Prices", "task.yaml", task_id="prices")
        state.track_semantic_changes(first, [product(NORTH, 21), product(SOUTH, 30)], notification=notice)
        second = state.start_run("Prices", "task.yaml", task_id="prices")
        record = product(NORTH, 10)
        state.track_semantic_changes(second, [record], notification=notice)
        body = json.loads(state.rows("SELECT body_json FROM target_deliveries")[0]["body_json"])
        # Fixture as stored by a prior version: its id has no source URL.
        legacy_id = uuid.uuid5(uuid.NAMESPACE_URL, json_text([
            second, "id:prices", "", "item", record_identity(record.data), semantic_hash(record.data),
        ])).hex
        body["event_id"] = legacy_id
        with state.conn:
            state.conn.execute(
                "UPDATE target_deliveries SET event_id=?,body_json=?,status='submitted',attempts=2",
                (legacy_id, json_text(body)),
            )
        original = state.rows("SELECT * FROM target_deliveries")[0]
    with StateStore(path) as state:
        state.reset_record_stage(second)
        state.track_semantic_changes(second, [product(SOUTH, 10), product(NORTH, 10)], notification=notice)
        assert state.rows("SELECT * FROM target_deliveries WHERE event_id=?", (legacy_id,)) == [original]
    receipts = report(config)["deliveries"]
    assert sorted((row["status"], row["attempts"]) for row in receipts) == [("pending", 0), ("submitted", 2)]
    assert {row["event_id"] for row in receipts} > {legacy_id}
