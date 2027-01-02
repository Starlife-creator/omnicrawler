"""Per-object revisit scheduling: calendar, rate, evidence and due-index behaviour."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from omnicrawler.core.models import FetchResult
from omnicrawler.scheduling.change_detector import ChangeDetector, MonitorRule
from omnicrawler.scheduling.monitor_store import MonitorStore
from omnicrawler.scheduling.revisit import (
    RevisitPolicy,
    RevisitState,
    observe_success,
    observe_unverified,
    plan_due,
)


def _epoch(value: str) -> float:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.timestamp()


def _policy(**overrides) -> RevisitPolicy:
    data = {"min_interval": 0, "max_interval": 100, "latest_interval": 200, "target_probability": 0.5}
    data.update(overrides)
    return RevisitPolicy.from_mapping(data, 100)


def test_calendar_interprets_local_zone_and_skips_holidays() -> None:
    policy = RevisitPolicy.from_mapping({
        "timezone": "Asia/Shanghai", "daily": ["09:00"], "weekdays": [0, 1, 2, 3, 4],
        "holidays": ["2027-01-04"], "max_interval": 86_400,
    }, 86_400)
    # 2027-01-01 is Friday; 00:00 UTC is 08:00 in Shanghai.
    next_slot = policy.next_calendar_trigger(_epoch("2027-01-01T00:00:00+00:00"))
    assert next_slot == _epoch("2027-01-01T01:00:00+00:00")
    # After Friday 09:00 local, Monday is a holiday, so the next slot is Tuesday.
    later = policy.next_calendar_trigger(_epoch("2027-01-01T02:00:00+00:00"))
    assert later == _epoch("2027-01-05T01:00:00+00:00")


def test_dst_slot_keeps_local_clock_and_postpones_nonexistent_time() -> None:
    policy = RevisitPolicy.from_mapping({
        "timezone": "America/New_York", "daily": ["09:00"], "max_interval": 86_400,
    }, 86_400)
    # 2027-03-14 is the US spring-forward date: 09:00 EDT is 13:00 UTC.
    after = _epoch("2027-03-13T15:00:00+00:00")
    assert policy.next_calendar_trigger(after) == _epoch("2027-03-14T13:00:00+00:00")
    gap = RevisitPolicy.from_mapping({
        "timezone": "America/New_York", "daily": ["02:30"], "max_interval": 86_400,
    }, 86_400)
    # 02:30 does not exist on that day; keep the trigger at the next valid local minute.
    assert gap.next_calendar_trigger(_epoch("2027-03-14T06:00:00+00:00")) == _epoch("2027-03-14T07:00:00+00:00")


def test_no_baseline_is_due_immediately() -> None:
    state = RevisitState(rule_id="r")
    next_due, latest, reason = _policy().schedule(state, 1_000.0)
    assert next_due == latest == 1_000.0
    assert reason == "no_baseline"


def test_rate_hint_importance_and_cost_move_due_time() -> None:
    state = RevisitState(rule_id="r", last_success=1_000.0, evidence_version="h")
    slow = _policy(rate_hint_per_day=1, latest_interval=86_400, max_interval=86_400)
    fast = _policy(rate_hint_per_day=24, latest_interval=86_400, max_interval=86_400)
    slow_due, _, _ = slow.schedule(state, 1_000.0)
    fast_due, _, _ = fast.schedule(state, 1_000.0)
    assert fast_due < slow_due
    important = _policy(rate_hint_per_day=1, importance=100, latest_interval=86_400, max_interval=86_400)
    important_due, _, _ = important.schedule(state, 1_000.0)
    assert important_due < slow_due
    expensive = _policy(rate_hint_per_day=1, cost=100, latest_interval=86_400, max_interval=86_400)
    expensive_due, _, _ = expensive.schedule(state, 1_000.0)
    assert expensive_due > slow_due


def test_observed_change_rate_accelerates_only_after_evidence() -> None:
    policy = _policy(rate_hint_per_day=0, latest_interval=86_400, max_interval=86_400)
    state = RevisitState(rule_id="r", last_success=1_000.0, evidence_version="h1")
    observe_success(policy, state, 2_000.0, "h2", changed=True)
    first_due = state.next_due
    assert state.changes == 1 and state.rate_samples == 1
    before_rate = state.rate(0, policy.max_interval, None)
    observe_success(policy, state, 3_000.0, "h2", changed=False)
    assert state.changes == 1 and state.rate_samples == 2
    assert state.next_due is not None and first_due is not None
    # More exposure without another change lowers the posterior rate.
    assert state.rate(0, policy.max_interval, None) < before_rate


def test_unverified_response_never_renews_evidence_or_deadline() -> None:
    policy = _policy()
    state = RevisitState(rule_id="r", last_success=1_000.0, evidence_version="h1",
                         next_due=1_100.0, latest_due=1_200.0)
    observe_unverified(policy, state, 1_050.0, "UnverifiedMonitorResponseError")
    assert state.last_success == 1_000.0
    assert state.evidence_version == "h1"
    assert state.next_due == 1_100.0 and state.latest_due == 1_200.0
    assert state.retry_after == 1_051.0 and state.unverified == 1
    observe_unverified(policy, state, 1_051.0, "UnverifiedMonitorResponseError")
    assert state.retry_after == 1_053.0 and state.next_due == 1_100.0



def test_store_due_index(tmp_path: Path) -> None:
    store = MonitorStore(tmp_path / "monitor")
    for index in range(12):
        state = RevisitState(rule_id=f"r{index}", next_due=100.0 + index, latest_due=200.0 + index)
        store.revisit_save(state.rule_id, state.to_dict())
    assert [s["rule_id"] for s in store.revisit_due(103.5)] == ["r0", "r1", "r2", "r3"]
    assert [s["rule_id"] for s in store.revisit_due(103.5, limit=2)] == ["r0", "r1"]
    assert [s["rule_id"] for s in store.revisit_overdue(206.0)] == ["r0", "r1", "r2", "r3", "r4", "r5", "r6"]
    with sqlite3.connect(store.path) as connection:
        plan = " ".join(row[3] for row in connection.execute(
            "EXPLAIN QUERY PLAN SELECT state_json FROM revisit WHERE next_due IS NOT NULL "
            "AND next_due<=? ORDER BY next_due LIMIT ?", (103.5, 2)))
    assert "revisit_next_due" in plan


def test_plan_groups_same_url_and_reports_deferred_and_overdue() -> None:
    policies = {f"r{i}": _policy() for i in range(4)}
    urls = {"r0": "https://a.example", "r1": "https://a.example",
            "r2": "https://b.example", "r3": "https://c.example"}
    states = [
        RevisitState(rule_id="r0", next_due=50.0, latest_due=90.0),
        RevisitState(rule_id="r1", next_due=51.0, latest_due=90.0),
        RevisitState(rule_id="r2", next_due=52.0, latest_due=90.0),
        RevisitState(rule_id="r3", next_due=53.0, latest_due=120.0),
    ]
    plan = plan_due(states, policies, urls, now=100.0, budget=1)
    assert plan["selected"] == ["r0", "r1"]
    assert plan["deferred"] == ["r2", "r3"]
    assert plan["overdue"] == ["r0", "r1", "r2"]
    assert plan["physical_fetches"] == 1 and plan["feasible"] is False


def _adaptive(**revisit) -> MonitorRule:
    data = {"min_interval": 0, "max_interval": 100, "latest_interval": 200}
    data.update(revisit)
    return MonitorRule(url="https://example.org/page", rule_id="adaptive", revisit_mode="adaptive", revisit=data)


def test_detector_waits_for_due_and_keeps_age(tmp_path: Path, monkeypatch) -> None:
    detector = ChangeDetector(data_dir=tmp_path / "monitor")
    detector.add_rule(_adaptive())
    state = {"html": "<html>v1</html>"}
    calls = {"n": 0}

    async def content(_self, _url: str) -> str:
        calls["n"] += 1
        return state["html"]

    monkeypatch.setattr(ChangeDetector, "_fetch_content", content)
    t0 = datetime.now(tz=UTC).timestamp() + 1.0
    assert asyncio.run(detector.check_due(budget=10, now=datetime.fromtimestamp(t0, UTC))) == []
    assert calls["n"] == 1
    first = detector.revisit_report()["adaptive"]
    assert first["last_success"] is not None and first["evidence_version"]
    assert first["next_due"] is not None and first["next_due"] != first["last_success"]
    # Before the due point a second cycle does not fetch or renew anything.
    assert asyncio.run(detector.check_due(budget=10, now=datetime.fromtimestamp(t0 + 10, UTC))) == []
    assert calls["n"] == 1
    after = detector.revisit_report()["adaptive"]
    assert after["last_success"] == first["last_success"]
    state["html"] = "<html>v2</html>"
    events = asyncio.run(detector.check_due(budget=10, now=datetime.fromtimestamp(t0 + 201, UTC)))
    assert calls["n"] == 2 and len(events) == 1
    assert events[0].rule_id == "adaptive"


def test_detector_unverified_304_without_baseline_stays_due(tmp_path: Path, monkeypatch) -> None:
    detector = ChangeDetector(data_dir=tmp_path / "monitor")
    detector.add_rule(_adaptive())

    async def content(self, _url: str) -> str | None:
        self._fetch_errors[_url] = "UnverifiedMonitorResponseError"
        return None

    monkeypatch.setattr(ChangeDetector, "_fetch_content", content)
    t0 = datetime.now(tz=UTC).timestamp() + 1.0
    assert asyncio.run(detector.check_due(budget=10, now=datetime.fromtimestamp(t0, UTC))) == []
    report = detector.revisit_report()["adaptive"]
    assert report["last_success"] is None and report["evidence_version"] == ""
    assert report["unverified"] == 1 and report["retry_after"] is not None
    plan = detector.plan_revisit(budget=10, now=datetime.fromtimestamp(t0 + 0.5, UTC))
    assert plan["selected"] == []
    later = detector.plan_revisit(budget=10, now=datetime.fromtimestamp(t0 + 10, UTC))
    assert later["selected"] == ["adaptive"]


def test_same_url_rules_share_one_fetch_in_a_cycle(tmp_path: Path, monkeypatch) -> None:
    detector = ChangeDetector(data_dir=tmp_path / "monitor")
    first = _adaptive()
    second = _adaptive()
    second.rule_id = "adaptive2"
    second.url = first.url
    detector.add_rule(first)
    detector.add_rule(second)
    calls = {"n": 0}

    async def content(_self, _url: str) -> str:
        calls["n"] += 1
        return "<html>same</html>"

    monkeypatch.setattr(ChangeDetector, "_fetch_content", content)
    now = datetime.fromtimestamp(datetime.now(tz=UTC).timestamp() + 1, UTC)
    assert asyncio.run(detector.check_due(budget=1, now=now)) == []
    assert calls["n"] == 1
    report = detector.revisit_report()
    assert report["adaptive"]["last_success"] == report["adaptive2"]["last_success"]


def test_cancel_leaves_revisit_state_untouched(tmp_path: Path, monkeypatch) -> None:
    detector = ChangeDetector(data_dir=tmp_path / "monitor")
    detector.add_rule(_adaptive())
    state = {"html": "<html>v1</html>"}
    calls = {"n": 0}

    async def content(_self, _url: str) -> str:
        calls["n"] += 1
        return state["html"]

    monkeypatch.setattr(ChangeDetector, "_fetch_content", content)
    t0 = datetime.fromtimestamp(datetime.now(tz=UTC).timestamp() + 1, UTC)
    asyncio.run(detector.check_due(budget=10, now=t0))
    before = detector.revisit_report()
    detector.cancel()
    state["html"] = "<html>changed but cancelled</html>"
    assert asyncio.run(detector.check_due(budget=10, now=datetime.fromtimestamp(t0.timestamp() + 201, UTC))) == []
    assert calls["n"] == 1
    after = detector.revisit_report()
    assert after["adaptive"]["last_success"] == before["adaptive"]["last_success"]
    assert after["adaptive"]["evidence_version"] == before["adaptive"]["evidence_version"]


def test_check_all_budget_caps_distinct_urls_and_shares_same_url(tmp_path: Path, monkeypatch) -> None:
    detector = ChangeDetector(data_dir=tmp_path / "monitor")
    first = MonitorRule(url="https://example.org/a", rule_id="a1", check_interval=60)
    second = MonitorRule(url="https://example.org/a", rule_id="a2", check_interval=60)
    third = MonitorRule(url="https://example.org/b", rule_id="b1", check_interval=60)
    for rule in (first, second, third):
        detector.add_rule(rule)
    fetched: list[str] = []

    async def content(_self, url: str) -> str:
        fetched.append(url)
        return "<html>" + url + "</html>"

    monkeypatch.setattr(ChangeDetector, "_fetch_content", content)
    moment = datetime.now(tz=UTC)
    assert asyncio.run(detector.check_all(budget=1, now=moment)) == []
    assert fetched.count("https://example.org/a") == 1
    assert fetched.count("https://example.org/b") == 0
    assert asyncio.run(detector.check_all(budget=1, now=moment + timedelta(seconds=1))) == []
    assert fetched.count("https://example.org/b") == 1


def test_check_all_fixed_uses_virtual_clock(tmp_path: Path, monkeypatch) -> None:
    detector = ChangeDetector(data_dir=tmp_path / "monitor")
    rule = MonitorRule(url="https://example.org/fixed", rule_id="fixed", check_interval=60)
    detector.add_rule(rule)
    state = {"html": "<html>v1</html>"}
    calls = {"n": 0}

    async def content(_self, _url: str) -> str:
        calls["n"] += 1
        return state["html"]

    monkeypatch.setattr(ChangeDetector, "_fetch_content", content)
    t0 = datetime.now(tz=UTC) + timedelta(seconds=1)
    assert asyncio.run(detector.check_all(now=t0)) == []
    assert calls["n"] == 1
    assert asyncio.run(detector.check_all(now=t0 + timedelta(seconds=30))) == []
    assert calls["n"] == 1
    state["html"] = "<html>v2</html>"
    events = asyncio.run(detector.check_all(now=t0 + timedelta(seconds=61)))
    assert calls["n"] == 2 and len(events) == 1


def test_change_followup_window_rechecks_soon_then_returns_to_normal_schedule() -> None:
    policy = RevisitPolicy.from_mapping({
        "min_interval": 0, "max_interval": 86_400, "latest_interval": 86_400,
        "followup_interval": 10, "followup_window": 30,
    }, 86_400)
    state = RevisitState(rule_id="r", last_success=0.0, evidence_version="h1")
    observe_success(policy, state, 100.0, "h2", changed=True)
    assert state.schedule_reason == "followup" and state.next_due == 110.0
    observe_success(policy, state, 110.0, "h2", changed=False)
    assert state.schedule_reason == "followup" and state.next_due == 120.0
    observe_success(policy, state, 141.0, "h2", changed=False)
    assert state.schedule_reason != "followup"
    assert state.next_due is not None and state.next_due > 141.0


def test_followup_configuration_requires_both_bounds() -> None:
    try:
        RevisitPolicy.from_mapping({"followup_interval": 10, "followup_window": 0}, 100)
    except ValueError:
        return
    raise AssertionError("partial followup configuration must be rejected")


def test_rate_hint_is_a_floor_even_after_quiet_checks() -> None:
    policy = RevisitPolicy.from_mapping({
        "rate_hint_per_day": 12, "min_interval": 0, "max_interval": 86_400, "latest_interval": 86_400,
    }, 86_400)
    state = RevisitState(rule_id="r", last_success=1_000.0, evidence_version="h1")
    assert state.rate(0, policy.max_interval, policy.rate_hint_per_day) == 12 / 86_400
    observe_success(policy, state, 1_000.0 + 86_400.0, "h1", changed=False)
    assert state.rate(0, policy.max_interval, policy.rate_hint_per_day) == 12 / 86_400
    state.changes = 100
    assert state.rate(0, policy.max_interval, policy.rate_hint_per_day) > 12 / 86_400


class _ScriptedFetcher:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def fetch(self, request, *args, **kwargs):
        self.requests.append(request)
        status, headers, body = self.responses.pop(0)
        return FetchResult(request, request.url, status, headers, body, 0.01)


def test_matching_304_with_advice_and_baseline_renews_evidence(tmp_path, monkeypatch) -> None:
    fetcher = _ScriptedFetcher([
        (200, {"content-type": "text/html; charset=utf-8", "etag": "\"v1\""}, b"<html>same</html>"),
        (304, {"content-type": "text/html; charset=utf-8"}, b""),
    ])
    detector = ChangeDetector(
        data_dir=tmp_path / "monitor", fetcher=fetcher,
        revisit_advisor=lambda url: {"action": "conditional_revalidate"},
    )
    detector.add_rule(_adaptive())
    first = datetime.now(tz=UTC)
    asyncio.run(detector._check_rule("adaptive", first, None, force=True))
    assert fetcher.requests[0].headers == {}
    assert detector.revisit_report(now=first)["adaptive"]["conditional"] is True
    later = first + timedelta(seconds=1)
    asyncio.run(detector._check_rule("adaptive", later, None, force=True))
    assert fetcher.requests[1].headers.get("If-None-Match") == "\"v1\""
    report = detector.revisit_report(now=later)["adaptive"]
    assert report["unverified"] == 0 and report["last_success"] == later.isoformat()


def test_304_without_advice_does_not_renew_evidence(tmp_path, monkeypatch) -> None:
    fetcher = _ScriptedFetcher([
        (200, {"content-type": "text/html; charset=utf-8", "etag": "\"v1\""}, b"<html>same</html>"),
        (304, {"content-type": "text/html; charset=utf-8"}, b""),
    ])
    detector = ChangeDetector(data_dir=tmp_path / "monitor", fetcher=fetcher, revisit_advisor=None)
    detector.add_rule(_adaptive())
    first = datetime.now(tz=UTC)
    asyncio.run(detector._check_rule("adaptive", first, None, force=True))
    later = first + timedelta(seconds=1)
    asyncio.run(detector._check_rule("adaptive", later, None, force=True))
    assert fetcher.requests[1].headers == {}
    report = detector.revisit_report(now=later)["adaptive"]
    assert report["unverified"] == 1 and report["last_success"] == first.isoformat()


def test_304_without_baseline_never_creates_or_renews_evidence(tmp_path, monkeypatch) -> None:
    fetcher = _ScriptedFetcher([(304, {"content-type": "text/html; charset=utf-8"}, b"")])
    detector = ChangeDetector(
        data_dir=tmp_path / "monitor", fetcher=fetcher,
        revisit_advisor=lambda url: {"action": "conditional_revalidate"},
    )
    detector.add_rule(_adaptive())
    now = datetime.now(tz=UTC)
    asyncio.run(detector._check_rule("adaptive", now, None, force=True))
    report = detector.revisit_report(now=now)["adaptive"]
    assert fetcher.requests[0].headers == {}
    assert report["last_success"] is None and report["evidence_version"] == ""
    assert report["unverified"] == 1


def test_conditional_304_uses_observed_selector_value_and_keeps_confirmation(tmp_path: Path) -> None:
    fetcher = _ScriptedFetcher([
        (200, {"content-type": "text/html; charset=utf-8", "etag": '\"v1\"'}, b'<html><span id="a">12</span></html>'),
        (200, {"content-type": "text/html; charset=utf-8", "etag": '\"v2\"'}, b'<html><span id="a">22</span></html>'),
        (304, {"content-type": "text/html; charset=utf-8"}, b""),
        (304, {"content-type": "text/html; charset=utf-8"}, b""),
    ])
    detector = ChangeDetector(
        data_dir=tmp_path / "monitor", fetcher=fetcher,
        revisit_advisor=lambda url: {"action": "conditional_revalidate"},
    )
    detector.add_rule(MonitorRule(
        url="https://example.org/page", rule_id="adaptive-sel", selector="#a",
        consecutive_checks=2, revisit_mode="adaptive",
        revisit={"min_interval": 0, "max_interval": 100, "latest_interval": 200},
    ))
    first = datetime.now(tz=UTC)
    assert asyncio.run(detector._check_rule("adaptive-sel", first, None, force=True)) is None
    assert detector._check_results["adaptive-sel"]["status"] == "baseline"
    second = first + timedelta(seconds=1)
    assert asyncio.run(detector._check_rule("adaptive-sel", second, None, force=True)) is None
    assert detector._check_results["adaptive-sel"]["status"] == "awaiting_confirmation"
    rule = detector.get_rule("adaptive-sel")
    assert rule.observed_content == "22" and rule.candidate_count == 1
    third = second + timedelta(seconds=1)
    event = asyncio.run(detector._check_rule("adaptive-sel", third, None, force=True))
    assert event is not None and event.current_content == "22"
    assert fetcher.requests[2].headers.get("If-None-Match") == '\"v2\"'
    assert rule.last_content == "22"
    # A further matching 304 after the event is an unchanged confirmation,
    # not an empty re-extraction through the selector.
    fourth = third + timedelta(seconds=1)
    assert asyncio.run(detector._check_rule("adaptive-sel", fourth, None, force=True)) is None
    assert detector._check_results["adaptive-sel"]["status"] == "unchanged"
    assert rule.observed_content == "22"


def test_shared_conditional_304_keeps_each_rules_selector_value(tmp_path: Path) -> None:
    fetcher = _ScriptedFetcher([
        (200, {"content-type": "text/html; charset=utf-8", "etag": '\"v1\"'},
         b'<html><span id="a">12</span><span id="b">34</span></html>'),
        (304, {"content-type": "text/html; charset=utf-8"}, b""),
    ])
    detector = ChangeDetector(
        data_dir=tmp_path / "monitor", fetcher=fetcher,
        revisit_advisor=lambda url: {"action": "conditional_revalidate"},
    )
    for rid, selector in (("rule-a", "#a"), ("rule-b", "#b")):
        detector.add_rule(MonitorRule(
            url="https://example.org/shared", rule_id=rid, selector=selector,
            revisit_mode="adaptive",
            revisit={"min_interval": 0, "max_interval": 100, "latest_interval": 200},
        ))
    first = datetime.now(tz=UTC)
    cache: dict = {}
    assert asyncio.run(detector._check_rule("rule-a", first, cache, force=True)) is None
    assert asyncio.run(detector._check_rule("rule-b", first, cache, force=True)) is None
    assert len(fetcher.requests) == 1
    second = first + timedelta(seconds=1)
    cache = {}
    assert asyncio.run(detector._check_rule("rule-a", second, cache, force=True)) is None
    assert asyncio.run(detector._check_rule("rule-b", second, cache, force=True)) is None
    assert len(fetcher.requests) == 2, "same-URL rules must share the conditional fetch"
    assert detector._check_results["rule-a"]["status"] == "unchanged"
    assert detector._check_results["rule-b"]["status"] == "unchanged"
    assert detector.get_rule("rule-a").observed_content == "12"
    assert detector.get_rule("rule-b").observed_content == "34"


def test_check_all_new_same_url_rule_does_not_inherit_other_rules_304(tmp_path: Path) -> None:
    """A conditional 304 from an established rule must not baseline a new same-URL rule."""
    fetcher = _ScriptedFetcher([
        (200, {"content-type": "text/html; charset=utf-8", "etag": '"v1"'},
         b'<html><span id="a">12</span><span id="b">22</span></html>'),
        (304, {"content-type": "text/html; charset=utf-8"}, b""),
        (200, {"content-type": "text/html; charset=utf-8", "etag": '"v1"'},
         b'<html><span id="a">12</span><span id="b">22</span></html>'),
    ])
    detector = ChangeDetector(
        data_dir=tmp_path / "monitor", fetcher=fetcher,
        revisit_advisor=lambda url: {"action": "conditional_revalidate"},
    )
    policy = {"min_interval": 0, "max_interval": 2, "latest_interval": 2}
    detector.add_rule(MonitorRule(
        url="https://example.org/shared", rule_id="A-old", selector="#a",
        revisit_mode="adaptive", revisit=dict(policy),
    ))
    t0 = datetime.now(tz=UTC) + timedelta(seconds=1)
    assert asyncio.run(detector.check_all(budget=1, now=t0)) == []
    a_due = detector._revisit["A-old"].next_due
    assert a_due is not None
    detector.add_rule(MonitorRule(
        url="https://example.org/shared", rule_id="B-new", selector="#b",
        revisit_mode="adaptive", revisit=dict(policy),
    ))
    # Both rules are due at t1; A is earlier so it is selected first under budget=1.
    b_state = detector._revisit["B-new"]
    b_state.next_due = a_due + 0.5
    b_state.latest_due = b_state.next_due
    t1 = datetime.fromtimestamp(a_due + 1.0, UTC)
    assert asyncio.run(detector.check_all(budget=1, now=t1)) == []
    assert len(fetcher.requests) == 3, "new rule must fetch its own representation, not reuse a 304"
    assert fetcher.requests[1].headers.get("If-None-Match") == '"v1"'
    assert fetcher.requests[2].headers == {}
    b_rule = detector.get_rule("B-new")
    assert b_rule.last_content == "22" and b_rule.last_hash == detector._compute_hash("22")
    assert detector._check_results["A-old"]["status"] == "unchanged"
    assert detector._check_results["B-new"]["status"] == "baseline"


def test_same_url_rules_with_different_validators_do_not_share_a_304(tmp_path: Path) -> None:
    fetcher = _ScriptedFetcher([
        (200, {"content-type": "text/html; charset=utf-8", "etag": '"v1"'},
         b'<html><span id="a">12</span><span id="b">34</span></html>'),
        (304, {"content-type": "text/html; charset=utf-8"}, b""),
        (200, {"content-type": "text/html; charset=utf-8", "etag": '"v0"'},
         b'<html><span id="a">12</span><span id="b">44</span></html>'),
    ])
    detector = ChangeDetector(
        data_dir=tmp_path / "monitor", fetcher=fetcher,
        revisit_advisor=lambda url: {"action": "conditional_revalidate"},
    )
    for rid, selector in (("rule-a", "#a"), ("rule-b", "#b")):
        detector.add_rule(MonitorRule(
            url="https://example.org/shared", rule_id=rid, selector=selector,
            revisit_mode="adaptive",
            revisit={"min_interval": 0, "max_interval": 100, "latest_interval": 200},
        ))
    first = datetime.now(tz=UTC)
    cache: dict = {}
    assert asyncio.run(detector._check_rule("rule-a", first, cache, force=True)) is None
    assert asyncio.run(detector._check_rule("rule-b", first, cache, force=True)) is None
    assert len(fetcher.requests) == 1
    detector._revisit["rule-b"].etag = '"v0"'
    second = first + timedelta(seconds=1)
    cache = {}
    assert asyncio.run(detector._check_rule("rule-a", second, cache, force=True)) is None
    event = asyncio.run(detector._check_rule("rule-b", second, cache, force=True))
    assert event is not None and event.rule_id == "rule-b" and event.current_content == "44"
    assert len(fetcher.requests) == 3
    assert fetcher.requests[1].headers.get("If-None-Match") == '"v1"'
    assert fetcher.requests[2].headers.get("If-None-Match") == '"v0"'
    assert detector.get_rule("rule-b").last_content == "44"


def test_plan_revisit_does_not_scan_all_stored_objects(tmp_path: Path, monkeypatch) -> None:
    detector = ChangeDetector(data_dir=tmp_path / "monitor")
    rules = [_adaptive() for _ in range(1)]
    rules[0].rule_id = "due-one"
    for index in range(30):
        rule = _adaptive()
        rule.rule_id = f"future-{index}"
        rules.append(rule)
    for rule in rules:
        detector.add_rule(rule)
    now = datetime.now(tz=UTC).timestamp() + 10
    due_state = RevisitState(rule_id="due-one", next_due=now - 1, latest_due=now + 100)
    detector._store.revisit_save("due-one", due_state.to_dict())
    for index in range(30):
        future = RevisitState(rule_id=f"future-{index}", next_due=now + 10_000, latest_due=now + 20_000)
        detector._store.revisit_save(f"future-{index}", future.to_dict())
    def fail_full_scan():
        raise AssertionError("plan_revisit must not call revisit_all")
    monkeypatch.setattr(detector._store, "revisit_all", fail_full_scan)
    plan = detector.plan_revisit(budget=10, now=datetime.fromtimestamp(now, UTC))
    assert plan["selected"] == ["due-one"]
    assert plan["due_objects"] == 1
    assert plan["overdue"] == []

