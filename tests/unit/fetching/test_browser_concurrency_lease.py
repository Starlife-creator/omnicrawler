"""Browser subrequests respect the effective global concurrency cap."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from omnicrawler.fetching.browser_pool import PlaywrightPool
from omnicrawler.security.egress import EgressBroker
from tests.unit.egress.test_egress import _config, _Policy

URL = "https://api.example.com/start"


def _route(url: str, resource_type: str = "stylesheet", redirected_from=None):
    request = SimpleNamespace(
        url=url, headers={}, method="GET", resource_type=resource_type,
        redirected_from=redirected_from,
    )
    return SimpleNamespace(request=request, abort=MagicMock(), continue_=MagicMock())


def _pool(tmp_path, maximum_concurrency: int, **egress):
    egress.setdefault("maximum_requests", 20)
    egress.setdefault("maximum_concurrency", maximum_concurrency)
    config = _config(tmp_path, **egress)
    broker = EgressBroker(config, policy=_Policy())
    return PlaywrightPool(config, _Policy(), 0, broker), broker


def test_browser_child_acquires_its_own_slot_and_releases_after_finish(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=2)
    leases: dict[int, object] = {}
    first, second, third = (_route(f"https://api.example.com/{name}.css") for name in ("a", "b", "c"))
    with broker.request(URL, count_request=False):
        assert broker.snapshot().active == 1
        assert pool._guard_route(first, target_url=URL, concurrency_leases=leases) is False
        assert first.continue_.called and id(first.request) in leases
        assert broker.snapshot().active == 2
        assert pool._guard_route(second, target_url=URL, concurrency_leases=leases) is True
        second.abort.assert_called_once_with("blockedbyclient")
        assert id(second.request) not in leases and broker.snapshot().active == 2
        assert broker.snapshot().requests == 1
        assert leases.pop(id(first.request)) is first.request
        broker.release_concurrency_slot()
        assert broker.snapshot().active == 1
        assert pool._guard_route(third, target_url=URL, concurrency_leases=leases) is False
        assert broker.snapshot().active == 2
    for request in list(leases):
        leases.pop(request)
        broker.release_concurrency_slot()
    assert broker.snapshot().active == 0


def test_main_navigation_chain_uses_outer_seat_and_iframe_needs_another(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=2)
    leases: dict[int, object] = {}
    main = _route(URL, resource_type="document")
    redirect = _route("https://api.example.com/final", resource_type="document", redirected_from=main.request)
    iframe = _route("https://api.example.com/frame", resource_type="document")
    with broker.request(URL, count_request=False):
        assert pool._guard_route(main, target_url=URL, concurrency_leases=leases) is False
        assert pool._guard_route(redirect, target_url=URL, concurrency_leases=leases) is False
        assert broker.snapshot().active == 1 and leases == {}
        # A child frame is not the top-level navigation chain and acquires its own slot.
        assert pool._guard_route(iframe, target_url=URL, concurrency_leases=leases) is False
        assert broker.snapshot().active == 2 and id(iframe.request) in leases


def test_route_denial_after_slot_acquire_does_not_leak_or_overcharge(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=2, maximum_requests=1)
    broker.authorize("https://api.example.com/robots.txt")
    assert broker.snapshot().requests == 1
    leases: dict[int, object] = {}
    denied = _route("https://api.example.com/style.css")
    with broker.request(URL, count_request=False):
        assert pool._guard_route(denied, target_url=URL, concurrency_leases=leases) is True
        denied.abort.assert_called_once_with("blockedbyclient")
        assert leases == {} and broker.snapshot().active == 1 and broker.snapshot().requests == 1
    assert broker.snapshot().active == 0 and broker.snapshot().requests == 1


def test_release_is_idempotent_and_never_makes_active_negative(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=1)
    broker.acquire_concurrency_slot(URL)
    broker.release_concurrency_slot()
    broker.release_concurrency_slot()
    assert broker.snapshot().active == 0

