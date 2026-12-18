"""Browser subrequests respect the effective global concurrency cap."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from omnicrawler.fetching.browser_pool import PlaywrightPool
from omnicrawler.security.egress import EgressBroker
from tests.unit.egress.test_egress import _config, _Policy

URL = "https://api.example.com/start"
MAIN_FRAME = object()
CHILD_FRAME = object()


def _route(
    url: str, resource_type: str = "stylesheet", frame=CHILD_FRAME,
    redirected_from=None, redirected_to=None,
):
    request = SimpleNamespace(
        url=url, headers={}, method="GET", resource_type=resource_type, frame=frame,
        redirected_from=redirected_from, redirected_to=redirected_to,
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
    leases: dict[int, int] = {}
    first, second, third = (_route(f"https://api.example.com/{name}.css") for name in ("a", "b", "c"))
    with broker.request(URL, count_request=False):
        assert broker.snapshot().active == 1
        assert pool._guard_route(first, target_url=URL, concurrency_leases=leases) is False
        assert first.continue_.called and id(first.request) in leases
        assert isinstance(leases[id(first.request)], int) and broker.snapshot().active == 2
        assert pool._guard_route(second, target_url=URL, concurrency_leases=leases) is True
        second.abort.assert_called_once_with("blockedbyclient")
        assert id(second.request) not in leases and broker.snapshot().active == 2
        assert broker.snapshot().requests == 1
        token = leases.pop(id(first.request))
        broker.release_concurrency_slot(token)
        assert broker.snapshot().active == 1
        assert pool._guard_route(third, target_url=URL, concurrency_leases=leases) is False
        assert broker.snapshot().active == 2
    for token in list(leases.values()):
        broker.release_concurrency_slot(token)
    leases.clear()
    assert broker.snapshot().active == 0


def test_main_navigation_chain_uses_outer_seat_and_iframe_needs_another(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=2)
    leases: dict[int, int] = {}
    main = _route(URL, resource_type="document", frame=MAIN_FRAME)
    redirect = _route("https://api.example.com/final", resource_type="document", frame=MAIN_FRAME,
                      redirected_from=main.request)
    iframe = _route("https://api.example.com/frame", resource_type="document", frame=CHILD_FRAME)
    with broker.request(URL, count_request=False):
        assert pool._guard_route(main, target_url=URL, concurrency_leases=leases, main_frame=MAIN_FRAME) is False
        assert pool._guard_route(redirect, target_url=URL, concurrency_leases=leases, main_frame=MAIN_FRAME) is False
        assert broker.snapshot().active == 1 and leases == {}
        # A child frame is not the top-level navigation chain and acquires its own slot.
        assert pool._guard_route(iframe, target_url=URL, concurrency_leases=leases, main_frame=MAIN_FRAME) is False
        assert broker.snapshot().active == 2 and id(iframe.request) in leases


def test_main_frame_identity_does_not_depend_on_original_url_spelling(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=1)
    leases: dict[int, int] = {}
    stripped = _route("https://api.example.com/doc", resource_type="document", frame=MAIN_FRAME)
    with broker.request(URL, count_request=False):
        # With a main frame identity the normalized URL is still the outer seat.
        assert pool._guard_route(stripped, target_url=URL + "#section", concurrency_leases=leases,
                                 main_frame=MAIN_FRAME) is False
        assert broker.snapshot().active == 1 and leases == {}
        assert stripped.continue_.called and not stripped.abort.called


def test_redirected_subrequest_keeps_the_same_slot_until_its_target_settles(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=2)
    leases: dict[int, int] = {}
    first = _route("https://api.example.com/old.css")
    redirected = _route("https://api.example.com/new.css")
    first.request.redirected_to = redirected.request
    with broker.request(URL, count_request=False):
        assert pool._guard_route(first, target_url=URL, concurrency_leases=leases) is False
        assert broker.snapshot().active == 2
        pool._settle_concurrency_lease(first.request, leases=leases)
        assert id(first.request) not in leases and id(redirected.request) in leases
        assert broker.snapshot().active == 2
        pool._settle_concurrency_lease(redirected.request, leases=leases)
        assert leases == {} and broker.snapshot().active == 1
    assert broker.snapshot().active == 0


def test_route_denial_after_slot_acquire_does_not_leak_or_overcharge(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=2, maximum_requests=1)
    broker.authorize("https://api.example.com/robots.txt")
    assert broker.snapshot().requests == 1
    leases: dict[int, int] = {}
    denied = _route("https://api.example.com/style.css")
    with broker.request(URL, count_request=False):
        assert pool._guard_route(denied, target_url=URL, concurrency_leases=leases) is True
        denied.abort.assert_called_once_with("blockedbyclient")
        assert leases == {} and broker.snapshot().active == 1 and broker.snapshot().requests == 1
    assert broker.snapshot().active == 0 and broker.snapshot().requests == 1


def test_release_requires_the_exact_owned_token_and_cannot_steal_an_outer_slot(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=1)
    with broker.request(URL, count_request=False):
        with pytest.raises(ValueError):
            broker.release_concurrency_slot(999)
        assert broker.snapshot().active == 1
    token = broker.acquire_concurrency_slot(URL)
    assert broker.snapshot().active == 1
    broker.release_concurrency_slot(token)
    with pytest.raises(ValueError):
        broker.release_concurrency_slot(token)
    assert broker.snapshot().active == 0


def test_redirect_response_holds_lease_until_successor_request_settles(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=2)
    leases: dict[int, int] = {}
    redirecting: set[int] = set()
    first = _route("https://api.example.com/old.css")
    successor = _route("https://api.example.com/new.css", redirected_from=first.request)
    response = SimpleNamespace(status=302, headers={"location": "/new.css"}, request=first.request)
    with broker.request(URL, count_request=False):
        assert pool._guard_route(first, target_url=URL, concurrency_leases=leases) is False
        pool._note_redirecting_response(response, redirecting=redirecting)
        pool._settle_concurrency_lease(first.request, leases=leases, redirecting=redirecting)
        # A 302 'finished' event is not the end of the lease: the successor request
        # inherits it after Playwright creates that unrouted request.
        assert leases and broker.snapshot().active == 2
        pool._move_redirect_lease(successor.request, leases=leases, redirecting=redirecting)
        assert id(first.request) not in leases and id(successor.request) in leases
        pool._settle_concurrency_lease(successor.request, leases=leases, redirecting=redirecting)
        assert leases == {} and broker.snapshot().active == 1
    assert broker.snapshot().active == 0


def test_non_redirect_response_does_not_hold_a_lease(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=2)
    leases: dict[int, int] = {}
    redirecting: set[int] = set()
    first = _route("https://api.example.com/a.css")
    response = SimpleNamespace(status=200, headers={"content-type": "text/css"}, request=first.request)
    with broker.request(URL, count_request=False):
        assert pool._guard_route(first, target_url=URL, concurrency_leases=leases) is False
        pool._note_redirecting_response(response, redirecting=redirecting)
        assert redirecting == set()
        pool._settle_concurrency_lease(first.request, leases=leases, redirecting=redirecting)
        assert leases == {} and broker.snapshot().active == 1


def test_main_frame_fetch_is_not_given_the_outer_navigation_seat(tmp_path):
    pool, broker = _pool(tmp_path, maximum_concurrency=2)
    leases: dict[int, int] = {}
    fetch = _route("https://api.example.com/data", resource_type="fetch", frame=MAIN_FRAME)
    with broker.request(URL, count_request=False):
        assert pool._guard_route(fetch, target_url=URL, concurrency_leases=leases,
                                 main_frame=MAIN_FRAME) is False
        assert broker.snapshot().active == 2 and id(fetch.request) in leases
        assert fetch.continue_.called


def test_unleased_main_document_redirect_clears_stale_redirect_marker(tmp_path):
    pool, _broker = _pool(tmp_path, maximum_concurrency=2)
    leases: dict[int, int] = {}
    main = _route(URL, resource_type="document", frame=MAIN_FRAME)
    successor = _route("https://api.example.com/final", resource_type="document", frame=MAIN_FRAME,
                       redirected_from=main.request)
    redirecting = {id(main.request)}
    pool._move_redirect_lease(successor.request, leases=leases, redirecting=redirecting)
    assert redirecting == set() and leases == {}

