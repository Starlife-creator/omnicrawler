"""Pre-dispatch withdrawal is conservative on persistence errors and never recovers sent work."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from omnicrawler.core.errors import EgressDisabledError, TaskQuotaExhaustedError, TaskStoppedError
from omnicrawler.security.egress import EgressBroker
from tests.unit.egress.test_egress import _config, _Policy

URL = "https://api.example.com/data"


def test_last_slot_refunds_only_the_request_not_yet_handed_off(tmp_path):
    receipts = []
    broker = EgressBroker(_config(tmp_path, maximum_requests=2), policy=_Policy())
    capability = broker.issue_capability("reader", domains=["api.example.com"], purposes=["fetch"], maximum_requests=2)
    ready, release = Event(), Event()

    def save(payload):
        receipts.append(payload)
        if payload["requests"] == 2 and not ready.is_set():
            ready.set()
            assert release.wait(5)

    broker.bind_budget(None, save)

    def deferred():
        with broker.request(URL, capability=capability):
            pytest.fail("must never dispatch")

    with ThreadPoolExecutor(max_workers=1) as pool, broker.request(URL, capability=capability):
        future = pool.submit(deferred)
        try:
            assert ready.wait(5)
            broker.disconnect_task()
        finally:
            release.set()
        with pytest.raises(TaskStoppedError):
            future.result(timeout=5)
        assert [r["requests"] for r in receipts] == [0, 1, 2, 1]
        assert broker.snapshot().active == 1
        broker.reconnect_task()
        broker.authorize(URL, capability=capability)
        with pytest.raises(TaskQuotaExhaustedError):
            broker.authorize(URL)
    assert broker.snapshot().active == 0
    assert broker._capability_counts[capability.token] == 2
    records = [json.loads(s) for s in broker.audit_path.read_text(encoding="utf-8").splitlines()]
    assert [e["refunded"] for e in records if e["event"] == "request_withdrawn"] == [True]


def test_refund_failure_holds_the_slot(tmp_path):
    receipts = []
    config = _config(tmp_path, maximum_requests=1)
    broker = EgressBroker(config, policy=_Policy())

    def save(payload):
        if receipts and not payload["requests"]:
            raise OSError("no room")
        receipts.append(payload)
        if payload["requests"]:
            broker.disconnect_task()

    broker.bind_budget(None, save)
    with pytest.raises(OSError, match="no room"), broker.request(URL):
        pytest.fail("must never dispatch")
    assert broker.snapshot().active == 0
    assert broker.snapshot().requests == receipts[-1]["requests"] == 1
    assert "request_refund_unknown" in broker.audit_path.read_text(encoding="utf-8")
    broker.reconnect_task()
    resumed = EgressBroker(config, policy=_Policy())
    resumed.bind_budget(receipts[-1], receipts.append)
    for item in (broker, resumed):
        with pytest.raises(TaskQuotaExhaustedError):
            item.authorize(URL)


def test_stop_during_approval_never_charges(tmp_path):
    class Policy(_Policy):
        def approved_addresses(self, host, port):
            broker.disconnect_task()
            return super().approved_addresses(host, port)

    broker = EgressBroker(_config(tmp_path, maximum_requests=2), policy=Policy())
    receipts = []
    broker.bind_budget(None, receipts.append)
    with pytest.raises(EgressDisabledError):
        broker.authorize(URL)
    assert [r["requests"] for r in receipts] == [0]
