"""Deadline acceptance is opt-in for reads, never a generic retry on a side effect."""
from __future__ import annotations

import pytest

from omnicrawler.core.errors import EgressBudgetExceededError, TaskQuotaExhaustedError, TaskStoppedError
from omnicrawler.security.egress import EgressBroker
from tests.unit.egress.test_egress import _config, _Policy

URL = "https://api.example.com/data"


def test_late_read_does_not_refund_or_redeliver(tmp_path):
    broker = EgressBroker(_config(tmp_path, maximum_runtime_seconds=60), policy=_Policy())
    with pytest.raises(TaskQuotaExhaustedError), broker.request(URL, read_only=True):
        broker.record_response(9)
        broker._started -= 61
    assert broker.snapshot().requests == 1
    assert broker.snapshot().response_bytes == 9
    assert broker.snapshot().active == 0
    with pytest.raises(TaskQuotaExhaustedError), broker.request(URL, read_only=True):
        pytest.fail("must not start a new read")
    assert broker.snapshot().requests == 1


def test_late_read_keeps_cancellation_or_existing_failure(tmp_path):
    broker = EgressBroker(_config(tmp_path, maximum_runtime_seconds=60), policy=_Policy())
    with pytest.raises(TaskStoppedError), broker.request(URL, read_only=True):
        broker._started -= 61
        broker.disconnect_task()
    second = EgressBroker(_config(tmp_path, maximum_runtime_seconds=60), policy=_Policy())
    with pytest.raises(ValueError, match="existing"), second.request(URL, read_only=True):
        second._started -= 61
        raise ValueError("existing failure")


def test_external_write_is_not_reclassified_as_a_resumable_read(tmp_path):
    broker = EgressBroker(_config(tmp_path, maximum_runtime_seconds=60), policy=_Policy())
    with broker.request(URL, purpose="notification"):
        broker._started -= 61
    with pytest.raises(EgressBudgetExceededError) as exc, broker.request(URL, purpose="notification"):
        pytest.fail("must not start another write")
    assert not isinstance(exc.value, TaskQuotaExhaustedError)
    assert broker.snapshot().requests == 1
