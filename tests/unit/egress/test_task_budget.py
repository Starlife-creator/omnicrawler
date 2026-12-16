"""Reservations are shared with ordinary charges and survive a new broker."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Event

import pytest

from omnicrawler.core.errors import EgressBudgetExceededError, ResponseTooLargeError, TaskQuotaExhaustedError
from omnicrawler.security.egress import EgressBroker
from tests.unit.egress.test_egress import _config, _Policy

URL = "https://api.example.com/start"


def test_inflight_last_slot_and_interrupted_read(tmp_path):
    broker = EgressBroker(_config(tmp_path, maximum_bytes=12), policy=_Policy())
    pending, release = Event(), Event()
    saved: list[dict[str, int]] = []
    broker.bind_budget(None, saved.append)

    class Pending:
        def read(self, n):
            assert n == 10
            pending.set()
            assert release.wait(5)
            return b"short"

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(broker.read_body, Pending(), 10, url=URL)
        try:
            assert pending.wait(5)
            assert saved[-1]["bytes"] == 10
            with pytest.raises(EgressBudgetExceededError):
                broker.record_response(3)
            broker.record_response(2)
            with pytest.raises(TaskQuotaExhaustedError):
                broker.read_body(BytesIO(b"x"), 4, url=URL)
        finally:
            release.set()
        assert future.result() == b"short"
    assert saved[-1]["bytes"] == 7
    assert broker.read_body(BytesIO(b"12345"), 20, declared="5", url=URL) == b"12345"
    assert broker.snapshot().response_bytes == 12


def test_resume_retains_request_and_unsettled_read(tmp_path):
    config = _config(tmp_path, maximum_requests=1, maximum_bytes=16)
    receipts: list[dict[str, int]] = []
    first = EgressBroker(config, policy=_Policy())
    first.bind_budget(None, receipts.append)
    with first.request(URL):
        with pytest.raises(TaskQuotaExhaustedError):
            first.read_body(BytesIO(b""), 32, declared="17", url=URL)
        assert first.snapshot().response_bytes == 0
        assert first.read_body(BytesIO(b"abc"), 10, url=URL) == b"abc"
    second = EgressBroker(config, policy=_Policy())
    second.bind_budget(receipts[-2], receipts.append)
    assert second.snapshot().response_bytes == 10
    with pytest.raises(TaskQuotaExhaustedError):
        second.authorize(URL)
    with pytest.raises(EgressBudgetExceededError):
        second.bind_budget({"version": 1, "requests": True, "bytes": 0}, receipts.append)


def test_no_probe_past_global_limit_or_sse_line(tmp_path):
    broker = EgressBroker(_config(tmp_path, maximum_bytes=12))
    response = BytesIO(b"abc\n0123456789")
    assert broker.read_body(response, 20, line=True, url=URL) == b"abc\n"
    with pytest.raises(TaskQuotaExhaustedError):
        broker.read_body(response, 20, line=True, url=URL)
    assert response.tell() == broker.snapshot().response_bytes == 12
    with pytest.raises(TaskQuotaExhaustedError):
        broker.read_body(response, 20, url=URL)


def test_single_response_boundary(tmp_path):
    broker = EgressBroker(_config(tmp_path))
    body = BytesIO(b"012345")
    with pytest.raises(ResponseTooLargeError):
        broker.read_body(body, 5, url=URL)
    assert body.tell() == 5
    assert broker.read_body(BytesIO(b"01234"), 5, declared="5", url=URL) == b"01234"


def test_request_only_receipt_and_short_response(tmp_path):
    policy = _Policy()
    broker = EgressBroker(_config(tmp_path, maximum_requests=1), policy=policy)
    receipts: list[dict[str, int]] = []
    broker.bind_budget(None, receipts.append)
    broker.authorize(URL)
    assert broker.read_body(BytesIO(b"abc"), 10, declared="3", url=URL) == b"abc"
    assert receipts[-1]["bytes"] == 3
    with pytest.raises(TaskQuotaExhaustedError):
        broker.authorize(URL)
    assert policy.urls == [URL]
    with pytest.raises(ConnectionError):
        broker.read_body(BytesIO(b"abc"), 10, declared="8", url=URL)
    assert receipts[-1]["bytes"] == 6
