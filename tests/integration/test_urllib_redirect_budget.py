"""Refused urllib redirects must not consume an unissued request or its capability."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.errors import PermanentFetchError, TaskQuotaExhaustedError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.http_client import HTTPFetcher
from omnicrawler.security.egress import EgressBroker
from tests.integration.browser.test_browser_capture_origins import _site


@pytest.mark.parametrize(("limit", "repeat", "hops"), [(1, False, 1), (8, True, 4)])
def test_urllib_rejected_redirect_leaves_last_request_for_next_fetch(tmp_path, limit, repeat, hops):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            if self.path == "/direct":
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
                return
            self.send_response(302)
            self.send_header("Location", "/hop" if repeat or self.path == "/start" else "/extra")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    with _site(Handler) as port:
        base = f"http://127.0.0.1:{port}"
        maximum = hops + 2
        raw = {
            "project": {"name": "redirect", "workspace": str(tmp_path / "work")},
            "source": {"kind": "rest", "seeds": [base]},
            "http": {"delay_seconds": 0, "timeout_seconds": 5, "retries": 0, "keep_alive": False,
                     "allow_private_network": True, "max_redirects": limit},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                       "maximum_requests": maximum, "maximum_concurrency": 1},
        }
        cfg = AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path / "work")
        receipts = []
        broker = EgressBroker(cfg)
        broker.bind_budget(None, receipts.append)
        capability = broker.issue_capability(
            "local", domains=["127.0.0.1"], purposes=["fetch"], maximum_requests=maximum,
        )
        fetcher = HTTPFetcher(cfg, egress=broker, capability=capability)
        with pytest.raises(PermanentFetchError, match="HTTP 302"):
            fetcher.fetch(CrawlRequest(base + "/start"))
        assert calls == ["/start"] + ["/hop"] * hops
        assert broker.snapshot().requests == receipts[-1]["requests"] == len(calls)
        assert broker._capability_counts[capability.token] == len(calls)
        assert fetcher.fetch(CrawlRequest(base + "/direct")).body == b"ok"
        with pytest.raises(TaskQuotaExhaustedError):
            fetcher.fetch(CrawlRequest(base + "/direct"))
        assert calls == ["/start"] + ["/hop"] * hops + ["/direct"]
        assert broker.snapshot().requests == receipts[-1]["requests"] == maximum
        assert broker._capability_counts[capability.token] == maximum
        assert broker.snapshot().active == 0
