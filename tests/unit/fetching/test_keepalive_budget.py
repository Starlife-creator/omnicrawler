"""Every extra HTTP send needs a new grant; checking a redirect is not itself a send."""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from omnicrawler.core.errors import TaskQuotaExhaustedError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.http_client import HTTPFetcher
from tests.unit.fetching.test_keepalive_fetch import _config_with_egress


@pytest.mark.parametrize("case, limit", [("redirect", 1), ("redirect", 2), ("disconnect", 2), ("disconnect", 3)])
def test_keepalive_send_count(tmp_path, case, limit):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 5

        def do_GET(self):
            calls.append(self.path)
            if self.path == "/again" and calls.count("/again") == 1:
                # Server already received the request. Drop only its response.
                self.close_connection = True
                return
            if self.path == "/start" and case == "redirect":
                self.send_response(302)
                self.send_header("Location", "/end")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        base = f"http://127.0.0.1:{server.server_port}"
        cfg = _config_with_egress(tmp_path, base, maximum_requests=limit, maximum_concurrency=1,
                                  allowed_domains=["127.0.0.1"], allowed_ports=[server.server_port])
        fetcher = HTTPFetcher(cfg)
        receipts = []
        fetcher.egress.bind_budget(None, receipts.append)
        capability = fetcher.egress.issue_capability(
            "local", domains=["127.0.0.1"], purposes=["fetch"], maximum_requests=limit,
        )
        fetcher.capability = capability
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = base + "/start"
            if case == "disconnect":
                assert fetcher.fetch(CrawlRequest(url)).body == b"ok"
                url = base + "/again"
            expected = ["/start", "/end"] if case == "redirect" else ["/start", "/again", "/again"]
            if limit == len(expected):
                assert fetcher.fetch(CrawlRequest(url)).body == b"ok"
            else:
                with pytest.raises(TaskQuotaExhaustedError):
                    fetcher.fetch(CrawlRequest(url))
            assert calls == expected[:limit]
            assert receipts[-1]["requests"] == len(calls)
            assert fetcher.egress.snapshot().active == 0
            assert fetcher.egress._capability_counts[capability.token] == len(calls)
        finally:
            if fetcher._pool:
                fetcher._pool.close()
            server.shutdown()
            thread.join(5)
