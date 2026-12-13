import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.scheduling.change_detector import ChangeDetector, MonitorRule
from omnicrawler.security.egress import EgressBroker


def test_standalone_monitor_uses_guarded_http_path(tmp_path, monkeypatch):
    from omnicrawler.fetching import page_probe

    target = "https://example.invalid/monitor"
    body = "safe page €"
    calls: list[tuple[str, EgressBroker]] = []

    def safe_fetch(url: str, *, egress: EgressBroker) -> FetchResult:
        calls.append((url, egress))
        return FetchResult(
            request=CrawlRequest(url),
            final_url=url,
            status=200,
            headers={"content-type": 'text/html; charset="windows-1252"'},
            body=body.encode("cp1252"),
            elapsed_seconds=0.0,
        )

    monkeypatch.setattr(page_probe, "fetch_static_page", safe_fetch)
    detector = ChangeDetector(data_dir=tmp_path)
    with patch("urllib.request.urlopen", side_effect=AssertionError("direct transport")) as direct:
        assert asyncio.run(detector._fetch_content(target)) == body
    direct.assert_not_called()
    broker = detector.network_broker()
    assert isinstance(broker, EgressBroker)
    assert calls == [(target, broker)]


def test_failed_fetch_is_reported_as_failed_check(tmp_path):
    detector = ChangeDetector(data_dir=tmp_path)
    rule = MonitorRule(url="https://example.com", check_interval=0)
    detector.add_rule(rule)
    with patch.object(detector, "_fetch_content", new=AsyncMock(return_value=None)):
        assert asyncio.run(detector.check_rule(rule.rule_id)) is None
    assert detector.check_report()[rule.rule_id]["status"] == "failed"
    assert rule.last_hash is None


def test_retry_only_builds_broker_with_explicit_notification_scope(tmp_path):
    detector = ChangeDetector(data_dir=tmp_path)
    detector.add_rule(MonitorRule(url="https://example.com", webhook_url="https://hooks.example.org/inbox"))
    broker = detector.network_broker()
    assert broker.credential_domains == ("hooks.example.org",)
    assert broker.credential_purposes == ("notification",)
    assert detector.network_broker() is broker


def test_injected_task_broker_is_not_widened(tmp_path):
    broker = object()
    detector = ChangeDetector(data_dir=tmp_path, egress=broker)
    assert detector.network_broker() is broker


@pytest.fixture(params=["shared_fetcher", "static_probe"])
def monitored_source(tmp_path, monkeypatch, request):
    from types import SimpleNamespace

    from omnicrawler.fetching import page_probe

    broker = object()
    calls = []
    url = "https://example.invalid/monitor"
    replies = []

    def fetch(req):
        assert req.url == url
        status, body = replies.pop(0)
        calls.append(status)
        return FetchResult(req, url, status, {"content-type": "text/plain"}, body, 0.0)

    def probe(target, *, egress):
        assert egress is broker
        return fetch(CrawlRequest(target))

    monkeypatch.setattr(page_probe, "fetch_static_page", probe)
    client = SimpleNamespace(fetch=fetch) if request.param == "shared_fetcher" else None

    def start(notices, confirmations=1):
        detector = ChangeDetector(data_dir=tmp_path, fetcher=client, egress=broker, on_notify=notices.append)
        rule = MonitorRule(url=url, rule_id="r", check_interval=0, consecutive_checks=confirmations)
        detector.add_rule(rule)
        return detector, rule

    return start, replies, calls


@pytest.mark.parametrize("status,body", [
    (204, b""), (205, b""), (206, b"partial"), (304, b""), (304, b"not proof"), (302, b"redirect"),
])
def test_monitor_unverified_response_cannot_create_or_renew_a_baseline(monitored_source, status, body):
    start, replies, calls = monitored_source
    notices = []
    detector, rule = start(notices)
    replies.extend([(status, body), (200, b"confirmed"), (status, body), (200, b"confirmed")])
    failure = {"status": "failed", "error_type": "UnverifiedMonitorResponseError"}
    assert asyncio.run(detector.check_all()) == []
    assert detector.check_report()["r"] == failure
    assert rule.last_checked is rule.observed_hash is rule.last_hash is None
    assert not detector._store.baselines() and not detector._store.observation_report("r")

    assert asyncio.run(detector.check_all()) == []
    assert detector.check_report()["r"]["status"] == "baseline"
    before, disk = rule.to_dict(), detector._store.baselines()
    assert asyncio.run(detector.check_all()) == []
    assert detector.check_report()["r"] == failure
    assert rule.to_dict() == before and detector._store.baselines() == disk
    assert len(detector._store.observation_report("r")) == 1
    assert asyncio.run(detector.check_all()) == []
    assert detector.check_report()["r"]["status"] == "unchanged"
    assert calls == [status, 200, status, 200] and not notices


@pytest.mark.parametrize("status,body", [(304, b""), (206, b"new")])
def test_monitor_pending_evidence_survives_unverified_check_and_restart(monitored_source, status, body):
    start, replies, calls = monitored_source
    notices = []
    detector, rule = start(notices, confirmations=2)
    replies.extend([(200, b"old"), (200, b"new"), (status, body), (200, b"new"), (200, b"new")])
    assert asyncio.run(detector.check_all()) == asyncio.run(detector.check_all()) == []
    assert detector.check_report()["r"]["status"] == "awaiting_confirmation"
    before, disk = rule.to_dict(), detector._store.baselines()
    assert asyncio.run(detector.check_all()) == [] and not notices
    assert detector.check_report()["r"]["status"] == "failed"
    assert rule.to_dict() == before and detector._store.baselines() == disk
    assert len(detector._store.observation_report("r")) == 2
    restored, copy = start(notices, confirmations=2)
    assert copy.last_content == "old" and copy.candidate_count == 1
    event, = asyncio.run(restored.check_all())
    assert event.previous_content == "old" and event.current_content == "new"
    assert asyncio.run(restored.check_all()) == []
    assert len(notices) == 1 and calls == [200, 200, status, 200, 200]


def test_monitor_complete_empty_200_is_a_real_observation(monitored_source):
    start, replies, calls = monitored_source
    notices = []
    detector, rule = start(notices)
    replies.extend([(200, b"before"), (200, b""), (200, b"")])
    assert asyncio.run(detector.check_all()) == []
    event, = asyncio.run(detector.check_all())
    assert event.previous_content == "before" and event.current_content == rule.last_content == ""
    assert asyncio.run(detector.check_all()) == []
    assert detector.check_report()["r"]["status"] == "unchanged"
    assert len(notices) == 1 and calls == [200, 200, 200]


@pytest.mark.parametrize("status", [204, 205, 206, 304])
def test_unverified_response_does_not_accelerate_the_next_poll(
    monitored_source, status, tmp_path, monkeypatch
):
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    from omnicrawler.scheduling import change_detector

    start, replies, calls = monitored_source
    notices = []
    detector, rule = start(notices)
    rule.check_interval = 3600
    now = datetime.now(UTC)
    clock = Mock(wraps=datetime)
    monkeypatch.setattr(change_detector, "datetime", clock)
    replies.extend([(200, b"old"), (status, b""), (200, b"old")])

    clock.now.return_value = now - timedelta(hours=1)
    assert asyncio.run(detector.check_all()) == []
    disk = detector._store.baselines()
    clock.now.return_value = now
    assert asyncio.run(detector.check_all()) == []
    assert detector.check_report()["r"]["status"] == "failed"
    assert rule.last_checked == now - timedelta(hours=1)
    assert detector._store.baselines() == disk

    clock.now.return_value = now + timedelta(seconds=30)
    assert asyncio.run(detector.check_all()) == []
    assert detector.check_report()["r"]["status"] == "not_due"
    restored = ChangeDetector(data_dir=tmp_path, fetcher=detector._fetcher, egress=detector.network_broker(), on_notify=notices.append)
    restored.add_rule(MonitorRule.from_dict(rule.to_dict()))
    clock.now.return_value = now + timedelta(seconds=3599)
    assert asyncio.run(restored.check_all()) == []
    assert restored.check_report()["r"]["status"] == "not_due"
    assert calls == [200, status] and restored._store.baselines() == disk

    clock.now.return_value = now + timedelta(seconds=3600)
    assert asyncio.run(restored.check_all()) == []
    assert restored.check_report()["r"]["status"] == "unchanged"
    assert calls == [200, status, 200] and not notices
