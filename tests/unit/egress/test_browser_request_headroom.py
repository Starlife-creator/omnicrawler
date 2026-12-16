"""Missing shared credit rejects browser dispatch without granting route permissions."""
from __future__ import annotations

import pytest

from omnicrawler.core.errors import TaskQuotaExhaustedError, TaskStoppedError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.browser_fetcher import BrowserFetcher
from omnicrawler.security.egress import EgressBroker
from tests.unit.egress.test_egress import _config, _Policy

URL = "https://api.example.com/start"


class _RendererReachedError(Exception):
    pass


@pytest.mark.parametrize("cap", [0, 1, 2])
def test_browser_dispatch_uses_observed_headroom_without_charging(tmp_path, monkeypatch, cap):
    cfg = _config(tmp_path, maximum_requests=cap)
    broker = EgressBroker(cfg, policy=_Policy())
    broker.authorize(URL)
    with BrowserFetcher(cfg, egress=broker) as fetcher:
        def selected(_request):
            raise _RendererReachedError

        monkeypatch.setattr(fetcher, "_playwright", selected)
        expected = TaskQuotaExhaustedError if cap == 1 else _RendererReachedError
        with pytest.raises(expected):
            fetcher.fetch(CrawlRequest(URL, render=True))
    assert broker.snapshot().requests == 1


def test_stop_after_preparation_has_priority_over_full_quota(tmp_path, monkeypatch):
    cfg = _config(tmp_path, maximum_requests=1)
    broker = EgressBroker(cfg, policy=_Policy())
    broker.authorize(URL)
    with BrowserFetcher(cfg, egress=broker) as fetcher:
        def stop(_url):
            broker.disconnect_task()

        def never_dispatched(_request):
            raise AssertionError("Stopped task reached Playwright")

        monkeypatch.setattr(fetcher.limiter, "wait", stop)
        monkeypatch.setattr(fetcher, "_playwright", never_dispatched)
        with pytest.raises(TaskStoppedError):
            fetcher.fetch(CrawlRequest(URL, render=True))
    assert broker.snapshot().requests == 1
