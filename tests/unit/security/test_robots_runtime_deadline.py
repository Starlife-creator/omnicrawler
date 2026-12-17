"""Owned/fake robots responses only: the task's existing read deadline."""

from __future__ import annotations

import errno
import io
import threading
import time
import urllib.error
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.errors import TaskQuotaExhaustedError, TaskStoppedError
from omnicrawler.fetching import sync_deadline
from omnicrawler.security.egress import EgressBroker
from omnicrawler.security.policy import RobotsPolicy

_BODY = b"User-agent: *\nDisallow: /private\n"
_ORIGIN = "http://127.0.0.1:7319"


def _config(tmp: Path, port: int, *, runtime: float = 10, fail_closed: bool = True) -> AppConfig:
    return AppConfig(
        tmp / "fixture.json", tmp,
        {
            "project": {"workspace": str(tmp)},
            "http": {"allow_private_network": True, "timeout_seconds": 2.75, "robots_fail_closed": fail_closed},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                       "maximum_requests": 4, "maximum_bytes": 1024, "maximum_runtime_seconds": runtime},
        },
        tmp,
    )


def test_pinned_robots_body_stops_before_ordinary_idle_timeout(tmp_path: Path) -> None:
    release = threading.Event()
    headers_sent = threading.Event()
    body_started = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/robots.txt":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(_BODY)))
            self.end_headers()
            self.wfile.flush()
            headers_sent.set()
            # An ordinary service has headers ready before its body. No
            # trickle or unsolicited traffic, and nothing beyond loopback.
            release.wait(2.5)
            body_started.set()
            try:
                self.wfile.write(_BODY)
            except OSError:
                pass

        def log_message(self, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        broker = EgressBroker(_config(tmp_path, server.server_port, runtime=0.65, fail_closed=False))
        robots = RobotsPolicy(broker.config, egress=broker)
        robots._safe_opener()  # Create local TLS context before the timed fixture.
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            broker._started = started = time.monotonic()
            with pytest.raises(TaskQuotaExhaustedError, match="网络运行时间预算"):
                robots.allowed(origin + "/private")
            assert headers_sent.is_set() and not body_started.is_set()
            assert time.monotonic() - started < 1.8
            snapshot = broker.snapshot()
            assert snapshot.requests == 1 and snapshot.active == 0
            # Conservative application grant: no claim these bytes arrived on the wire.
            assert snapshot.response_bytes == len(_BODY)
            assert robots.last_error is None and origin not in robots._cache and origin not in robots.ttl_sources
        finally:
            release.set()
            server.shutdown()
            worker.join(5)


class _File(io.BytesIO):
    status = 200
    headers = {"content-length": str(len(_BODY)), "ETag": '"fixture"'}

    def geturl(self) -> str:
        return _ORIGIN + "/robots.txt"


@pytest.mark.parametrize("late", [False, True])
def test_robots_revalidation_refreshes_cache_only_before_runtime_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: bool,
) -> None:
    broker = EgressBroker(_config(tmp_path, 7319, fail_closed=False))
    end = broker.runtime_deadline
    assert end is not None
    clock_is_late = False
    orig_clock = time.monotonic
    conditional_headers: list[str | None] = []
    response_file = io.BytesIO()

    class Opener:
        def open(self, request, timeout):
            nonlocal clock_is_late
            conditional_headers.append(request.get_header("If-none-match"))
            if len(conditional_headers) == 1:
                return _File(_BODY)
            clock_is_late = late
            raise urllib.error.HTTPError(request.full_url, 304, "Not Modified", {"Cache-Control": "max-age=20"},
                                         response_file)

    monkeypatch.setattr(sync_deadline, "time", SimpleNamespace(monotonic=lambda: end + 1 if clock_is_late else orig_clock()))
    robots = RobotsPolicy(broker.config, opener=Opener(), egress=broker)
    url = _ORIGIN + "/private"
    assert not robots.allowed(url)
    expired = replace(robots._cache[_ORIGIN], expires_at=orig_clock() - 1)
    robots._cache[_ORIGIN] = expired
    if late:
        with pytest.raises(TaskQuotaExhaustedError):
            robots.allowed(url)
        assert response_file.closed and robots._cache[_ORIGIN] is expired and robots.last_error is None
    else:
        assert not robots.allowed(url)
        refreshed = robots._cache[_ORIGIN]
        assert refreshed.policy is expired.policy and refreshed.expires_at > orig_clock()
    assert conditional_headers == [None, '"fixture"']
    assert broker.snapshot().requests == 2 and broker.snapshot().active == 0


@pytest.mark.parametrize("fail_closed", [True, False])
def test_ordinary_robots_idle_error_does_not_become_quota_without_a_runtime_limit(
    tmp_path: Path, fail_closed: bool,
) -> None:
    broker = EgressBroker(_config(tmp_path, 7319, runtime=0, fail_closed=fail_closed))

    class IdleOpener:
        def open(self, request, timeout):
            assert timeout == 2.75
            raise TimeoutError("fixture idle timeout")

    robots = RobotsPolicy(broker.config, opener=IdleOpener(), egress=broker)
    assert robots.allowed(_ORIGIN + "/private") is not fail_closed
    assert robots.last_error is not None and robots.last_error["kind"] == "timeout"
    assert broker.snapshot().requests == 1 and broker.snapshot().active == 0


@pytest.mark.parametrize("mode", ["late", "early", "unlimited"])
def test_robots_ordinary_transport_error_obeys_only_the_configured_acceptance_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    broker = EgressBroker(_config(tmp_path, 7319, runtime=0 if mode == "unlimited" else 10, fail_closed=False))
    end = broker.runtime_deadline
    clock_is_late = False
    orig_clock = time.monotonic

    class FailedRead(_File):
        headers = {"Content-Length": str(len(_BODY))}

        def read(self, _n: int = -1) -> bytes:
            nonlocal clock_is_late
            clock_is_late = mode == "late"
            raise OSError(errno.EIO, "ordinary synthetic IO failure")

    class Opener:
        def open(self, request, timeout):
            return FailedRead()

    monkeypatch.setattr(
        sync_deadline, "time",
        SimpleNamespace(monotonic=lambda: end + 1 if clock_is_late and end is not None else orig_clock()),
    )
    robots = RobotsPolicy(broker.config, opener=Opener(), egress=broker)

    if mode == "late":
        with pytest.raises(TaskQuotaExhaustedError):
            robots.allowed(_ORIGIN + "/private")
        assert _ORIGIN not in robots._cache and _ORIGIN not in robots.ttl_sources and robots.last_error is None
    else:
        assert robots.allowed(_ORIGIN + "/private")
        assert robots._cache[_ORIGIN].policy is True
        assert robots.last_error is not None and robots.last_error["kind"] == "other"
    snapshot = broker.snapshot()
    assert snapshot.active == 0 and snapshot.requests == 1 and snapshot.response_bytes == len(_BODY)


@pytest.mark.parametrize("mode", ["concurrent_stop", "pre_stopped", "wrapped_stop", "existing_quota"])
def test_robots_control_does_not_create_a_site_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    broker = EgressBroker(_config(tmp_path, 7319, runtime=10 if mode != "pre_stopped" else 0, fail_closed=False))
    late = False
    end = broker.runtime_deadline
    orig_clock = time.monotonic
    stop = TaskStoppedError("synthetic caller stopped")
    monkeypatch.setattr(
        sync_deadline, "time",
        SimpleNamespace(monotonic=lambda: end + 1 if late and end is not None else orig_clock()),
    )

    class StoppedRead(_File):
        headers = {"Content-Length": str(len(_BODY))}

        def read(self, _n: int = -1) -> bytes:
            nonlocal late
            late = True
            broker.disconnect_task()  # Controller wins over the elapsed deadline.
            raise OSError(errno.EIO, "synthetic response did not complete")

    class Opener:
        def open(self, request, timeout):
            if mode in {"pre_stopped", "existing_quota"}:
                pytest.fail("admission refusal must not call the opener")
            if mode == "wrapped_stop":
                raise urllib.error.URLError(stop)
            return StoppedRead()

    robots = RobotsPolicy(broker.config, opener=Opener(), egress=broker)
    if mode == "pre_stopped":
        broker.disconnect_task()
    if mode == "existing_quota":
        broker._started -= 20

    expected = TaskQuotaExhaustedError if mode == "existing_quota" else TaskStoppedError
    with pytest.raises(expected) as result:
        robots.allowed(_ORIGIN + "/private")
    if mode == "wrapped_stop":
        assert result.value is stop
    assert _ORIGIN not in robots._cache and _ORIGIN not in robots.ttl_sources and robots.last_error is None
    snapshot = broker.snapshot()
    assert snapshot.active == 0 and snapshot.requests == int(mode in {"concurrent_stop", "wrapped_stop"})
    assert snapshot.response_bytes == (len(_BODY) if mode == "concurrent_stop" else 0)


@pytest.mark.parametrize("fail_closed", [True, False])
def test_robots_control_keeps_existing_permission_failure_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_closed: bool,
) -> None:
    broker = EgressBroker(_config(tmp_path, 7319, fail_closed=fail_closed))
    end = broker.runtime_deadline
    assert end is not None
    orig_clock = time.monotonic
    late = False
    monkeypatch.setattr(sync_deadline, "time", SimpleNamespace(monotonic=lambda: end + 1 if late else orig_clock()))

    class Opener:
        def open(self, request, timeout):
            nonlocal late
            late = True
            raise PermissionError(errno.EACCES, "synthetic permission denied")

    robots = RobotsPolicy(broker.config, opener=Opener(), egress=broker)
    assert robots.allowed(_ORIGIN + "/private") is not fail_closed
    assert robots.last_error is not None and robots.last_error["kind"] == "other"
    assert broker.snapshot().requests == 1 and broker.snapshot().active == 0
