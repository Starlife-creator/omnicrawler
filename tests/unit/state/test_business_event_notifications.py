import json

from omnicrawler.core.models import ExtractedRecord
from omnicrawler.quality.notification_rules import validate_policy
from omnicrawler.state import StateStore


def observe(state, data, policy, task="deadline"):
    run = state.start_run("business", "task.yaml", task_id=task)
    state.track_semantic_changes(run, [ExtractedRecord("https://example.org/item", "item", {"id": 1, **data})],
        identity_fields=("id",), notification={"rule_id": "rule", "target_id": "webhook:test", "config_sha256": "a" * 64, "policy": policy})
    return run


def events(state, status="pending"):
    return [json.loads(row["body_json"]) for row in state.rows("SELECT body_json FROM target_deliveries WHERE status=? ORDER BY rowid", (status,))]


def test_deadline_direction_enters_actual_notification_and_filters(tmp_path):
    policy = {"semantic_fields": {"closing_time": {"kind": "deadline"}}, "event_types": ["advanced"]}
    with StateStore(tmp_path / "state.sqlite3") as state:
        observe(state, {"closing_time": "2026-10-10"}, policy)
        observe(state, {"closing_time": "2026-10-12"}, policy)
        assert not events(state)
        assert events(state, "suppressed")[0]["suppression_reason"] == "business_event_not_matched"
        observe(state, {"closing_time": "2026-10-09"}, policy)
        business = events(state)[0]["details"]["business_events"][0]
        assert business["event_type"] == "advanced" and business["field"] == "closing_time"
        assert business["before"] == "2026-10-10" and business["confidence"] is None
        assert len(state.rows("SELECT * FROM entity_observations")) == 3


def test_timezones_and_explicit_money_units_do_not_create_false_events(tmp_path):
    policy = {"semantic_fields": {"due": {"kind": "deadline"}, "total": {"kind": "amount", "unit_field": "unit", "currency_field": "currency"}},
              "event_types": ["advanced", "postponed", "amount_changed"]}
    with StateStore(tmp_path / "state.sqlite3") as state:
        observe(state, {"due": "2026-10-10T08:00:00+08:00", "total": 100, "unit": "万元", "currency": "CNY"}, policy)
        observe(state, {"due": "2026-10-10T00:00:00Z", "total": 1000000, "unit": "元", "currency": "CNY"}, policy)
        assert not events(state)
        assert {event["event_type"] for event in events(state, "suppressed")[0]["details"]["business_events"]} == {"unchanged"}


def test_missing_field_is_distinct_from_null_and_does_not_claim_withdrawal(tmp_path):
    policy = {"semantic_fields": {"life": {"kind": "status"}}, "event_types": ["withdrawn", "reappeared"]}
    with StateStore(tmp_path / "state.sqlite3") as state:
        observe(state, {"life": "withdrawn"}, policy)
        observe(state, {"life": None}, policy)
        observe(state, {}, policy)
        assert not events(state)
        suppressed = events(state, "suppressed")
        assert suppressed[0]["details"]["business_events"][0]["event_type"] == "field_changed"
        assert suppressed[1]["details"]["business_events"][0]["event_type"] == "field_removed"
        observe(state, {"life": "active"}, policy)
        assert events(state)[0]["details"]["business_events"][0]["event_type"] == "reappeared"


def test_semantics_preserve_confirmation_and_task_isolation(tmp_path):
    policy = {"semantic_fields": {"due": {"kind": "deadline"}}, "event_types": ["postponed"], "confirmations": 2}
    path = tmp_path / "state.sqlite3"
    with StateStore(path) as state:
        observe(state, {"due": "2026-10-10"}, policy)
        observe(state, {"due": "2026-10-12"}, policy)
        assert not events(state)
        observe(state, {"due": "2026-10-12"}, policy, task="other")
        assert not events(state)
    with StateStore(path) as state:
        observe(state, {"due": "2026-10-12"}, policy)
        assert len(events(state)) == 1


def test_invalid_semantic_policies_fail_closed():
    for policy in [{"event_types": ["advanced"]}, {"semantic_fields": {"due": {"kind": []}}},
                   {"semantic_fields": {"due": {"kind": "deadline", "unit_field": "unit"}}},
                   {"semantic_fields": {"due": {"kind": "deadline"}}, "event_types": ["unchanged"]}]:
        assert validate_policy(policy)


def test_unknown_status_does_not_prove_reappearance(tmp_path):
    policy = {"semantic_fields": {"life": {"kind": "status"}}, "event_types": ["reappeared"]}
    with StateStore(tmp_path / "state.sqlite3") as state:
        observe(state, {"life": "withdrawn"}, policy)
        observe(state, {"life": "unknown"}, policy)
        assert not events(state)
        assert events(state, "suppressed")[0]["details"]["business_events"][0]["event_type"] == "status_changed"


def test_explicit_offset_policy_suppresses_direction_but_keeps_raw_observation(tmp_path):
    policy = {"semantic_fields": {"due": {"kind": "deadline", "require_explicit_offset": True}},
              "event_types": ["postponed", "advanced"]}
    assert not validate_policy(policy)
    with StateStore(tmp_path / "state.sqlite3") as state:
        observe(state, {"due": "2025-07-24T14:00:00+02:00"}, policy)
        observe(state, {"due": "2025-08-08T14:00:00"}, policy)
        assert not events(state)
        uncertain = events(state, "suppressed")[0]["details"]["business_events"][0]
        assert uncertain["event_type"] == "field_changed" and uncertain["time_basis"] == "offset_unverified"
        assert uncertain["before"] == "2025-07-24T14:00:00+02:00" and uncertain["after"] == "2025-08-08T14:00:00"
        observe(state, {"due": "2025-08-08T14:00:00-00:00"}, policy)
        assert not events(state)
        assert events(state, "suppressed")[-1]["details"]["business_events"][0]["time_basis"] == "offset_unverified"
        observe(state, {"due": "2025-08-08T14:00:00+02:00"}, policy)
        assert len(events(state)) == 1
        observe(state, {"due": "2025-08-08T12:00:00Z"}, policy)
        assert len(events(state)) == 1
        equivalent = events(state, "suppressed")[-1]["details"]["business_events"][0]
        assert equivalent["event_type"] == "unchanged" and equivalent["time_basis"] == "explicit_offsets"
        observe(state, {"due": "2025-08-08T13:00:00Z"}, policy)
        assert len(events(state)) == 2
        match = events(state)[-1]["details"]["business_events"][0]
        assert match["event_type"] == "postponed" and match["time_basis"] == "explicit_offsets"


def test_explicit_offset_policy_is_only_a_boolean_date_option():
    for field in ({"kind": "status", "require_explicit_offset": True},
                  {"kind": "deadline", "require_explicit_offset": "true"}):
        assert validate_policy({"semantic_fields": {"field": field}})


def _price_policy(**extra):
    return {"semantic_fields": {"price": {"kind": "price", "unit_field": "unit",
                               "currency_field": "currency"}},
            "event_types": ["amount_changed"], **extra}


def _notification(policy):
    return {"rule_id": "rule", "target_id": "webhook:test", "config_sha256": "a" * 64,
            "policy": policy}


def test_price_policy_keeps_fixed_negatives_quiet_and_notifies_real_drop_once(tmp_path):
    policy = _price_policy()
    base = {"price": 100, "unit": "元", "currency": "CNY"}
    with StateStore(tmp_path / "state.sqlite3") as state:
        observe(state, base, policy)
        observe(state, {**base, "member_price": 80, "tier": "public"}, policy)
        observe(state, {**base, "member_price": 70, "tier": "member"}, policy)
        observe(state, {**base, "price": 0.01, "unit": "万元"}, policy)
        observe(state, {**base, "price": 0.01, "unit": "万元", "spec": "500g"}, policy)
        observe(state, {**base, "price": 0.01, "unit": "万元", "spec": "400g"}, policy)
        observe(state, {"price": 80, "unit": "元"}, policy)
        observe(state, {"price": 80, "currency": "CNY"}, policy)
        observe(state, {"unit": "元", "currency": "CNY"}, policy)
        run = state.start_run("business", "task.yaml", task_id="deadline")
        state.track_semantic_changes(run, [], identity_fields=("id",), notification=_notification(policy))
        assert not events(state)
        assert all(event["event_type"] != "amount_changed"
                   for row in events(state, "suppressed")
                   for event in row["details"].get("business_events", []))
        observe(state, {**base, "price": 90}, policy)
        pending = events(state)
        assert len(pending) == 1
        assert pending[0]["details"]["business_events"][0]["event_type"] == "amount_changed"
        observe(state, {**base, "price": 90}, policy)
        assert len(events(state)) == 1


def test_real_price_drop_waits_for_confirmation_and_notifies_only_once(tmp_path):
    policy = _price_policy(confirmations=2)
    base = {"price": 100, "unit": "元", "currency": "CNY"}
    dropped = {**base, "price": 80}
    with StateStore(tmp_path / "state.sqlite3") as state:
        observe(state, base, policy)
        observe(state, dropped, policy)
        assert not events(state)
        assert events(state, "suppressed")[-1]["suppression_reason"] == "awaiting_confirmation"
        observe(state, dropped, policy)
        pending = events(state)
        assert len(pending) == 1
        assert pending[0]["details"]["business_events"][0]["event_type"] == "amount_changed"
        observe(state, dropped, policy)
        assert len(events(state)) == 1


def test_a_real_drop_after_a_previous_misread_is_not_dismissed(tmp_path):
    policy = _price_policy()
    base = {"price": 110, "unit": "元", "currency": "CNY"}
    with StateStore(tmp_path / "state.sqlite3") as state:
        observe(state, base, policy)
        observe(state, {**base, "price": 80}, policy)
        pending = events(state)
        assert len(pending) == 1
        assert pending[0]["details"]["business_events"][0]["event_type"] == "amount_changed"
