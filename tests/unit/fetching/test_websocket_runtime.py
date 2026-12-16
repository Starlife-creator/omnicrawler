"""Use genuine, benign WebSocket peers to separate runtime and source deadlines."""
from __future__ import annotations

import logging
import threading
import time

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.errors import EgressBudgetExceededError, TaskQuotaExhaustedError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.streams import collect_websocket
from omnicrawler.security.egress import EgressBroker


@pytest.mark.parametrize("scenario", [
    "handshake", "receive", "partial", "dual-budget", "source-first", "source-open", "disabled",
    "subscribed", "subscribed-disabled", "subscribed-slow-open",
])
def test_websocket_open_receive_respect_distinct_time_limits(tmp_path, monkeypatch, scenario):
    serve = pytest.importorskip("websockets.sync.server").serve
    connection_closed = pytest.importorskip("websockets.exceptions").ConnectionClosed
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    quiet = logging.Logger("owned-websocket-deadline", level=logging.CRITICAL + 1)
    stop = threading.Event()
    events = []
    close_codes = []
    peer_closed = threading.Event()
    subscriptions = []
    payload = '{"item":"owned baseline","value":29}'

    def on_request(_conn, _request):
        events.append("upgrade")
        if scenario in {"handshake", "source-open", "subscribed-slow-open"}:
            stop.wait(1.4)
        return None

    def handler(conn):
        events.append("open")
        try:
            if scenario in {"partial", "dual-budget"}:
                conn.send(payload)
            elif scenario in {"disabled", "subscribed", "subscribed-disabled", "subscribed-slow-open"}:
                if scenario.startswith("subscribed"):
                    subscriptions.append(conn.recv(timeout=1))
                stop.wait(.8)
                conn.send(payload)
            conn.recv(timeout=2.5)
        except connection_closed:
            close_codes.append(conn.close_code)
            peer_closed.set()
        except TimeoutError:
            return

    with serve(handler, "127.0.0.1", 0, process_request=on_request, logger=quiet,
               ping_interval=None, open_timeout=2.5, close_timeout=.5) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.socket.getsockname()[1]
            url = f"ws://127.0.0.1:{port}/fixture"
            source = {"kind": "websocket", "duration_seconds": .25 if scenario == "source-first" else 1.6,
                      "open_timeout_seconds": .24 if scenario == "source-open" else 2}
            if scenario.startswith("subscribed"):
                source["subscribe"] = "fixture subscription"
            runtime = 0 if scenario in {"disabled", "subscribed-disabled"} else .6
            byte_cap = 12 if scenario == "dual-budget" else 1024
            config = AppConfig(tmp_path / "task.json", tmp_path, {
                "project": {"workspace": str(tmp_path / "work")},
                "source": source,
                "http": {"allow_private_network": True, "verify_tls": True},
                "egress": {"maximum_runtime_seconds": runtime, "maximum_requests": 4, "maximum_bytes": byte_cap,
                           "allowed_domains": ["127.0.0.1"], "allowed_ports": [port]},
            }, tmp_path / "work")
            broker = EgressBroker(config)
            start = time.monotonic()
            if scenario in {"handshake", "receive", "partial"}:
                with pytest.raises(TaskQuotaExhaustedError, match="网络运行时间预算已用尽"):
                    collect_websocket(config, CrawlRequest(url), egress=broker, max_messages=2)
                assert time.monotonic() - start < 1.15
            elif scenario in {"subscribed", "subscribed-slow-open"}:
                with pytest.raises(EgressBudgetExceededError) as error:
                    collect_websocket(config, CrawlRequest(url), egress=broker, max_messages=1)
                assert not isinstance(error.value, TaskQuotaExhaustedError)
                assert time.monotonic() - start < (2.0 if scenario == "subscribed-slow-open" else 1.15)
            elif scenario == "dual-budget":
                with pytest.raises(EgressBudgetExceededError, match="网络流量预算已用尽") as error:
                    collect_websocket(config, CrawlRequest(url), egress=broker, max_messages=2)
                assert not isinstance(error.value, TaskQuotaExhaustedError)
            elif scenario == "source-open":
                with pytest.raises(TimeoutError):
                    collect_websocket(config, CrawlRequest(url), egress=broker, max_messages=2)
                assert time.monotonic() - start < .6
            elif scenario == "source-first":
                assert collect_websocket(config, CrawlRequest(url), egress=broker, max_messages=2) == []
                assert time.monotonic() - start < .6
            else:
                results = collect_websocket(config, CrawlRequest(url), egress=broker, max_messages=1)
                assert [x.data for x in results] == [{"item": "owned baseline", "value": 29}]
                assert time.monotonic() - start > .7
            expect_open = scenario not in {"handshake", "source-open"}
            if expect_open:
                assert peer_closed.wait(.5) and close_codes == [1000]
            assert events == (["upgrade", "open"] if expect_open else ["upgrade"])
            assert subscriptions == (["fixture subscription"] if scenario in {"subscribed", "subscribed-disabled"} else [])
            snapshot = broker.snapshot()
            assert snapshot.active == 0 and snapshot.requests == 1
            paid = {"partial", "disabled", "subscribed-disabled"}
            assert snapshot.response_bytes == (len(payload.encode()) if scenario in paid else 0)
        finally:
            stop.set()
            server.shutdown()
            thread.join(timeout=5)
