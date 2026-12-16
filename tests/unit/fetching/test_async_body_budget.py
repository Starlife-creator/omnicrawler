"""Application bytes handed to the fetcher, not TCP or HTTPX prefetch."""
import asyncio
import gzip
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.errors import ResponseTooLargeError, TaskQuotaExhaustedError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.async_fetcher import HTTPXAsyncFetcher


@pytest.fixture
def endpoint(tmp_path, monkeypatch):
    httpx = pytest.importorskip("httpx")
    received = []
    waiting = asyncio.Event()
    original = httpx.Response.aiter_bytes

    async def observing(response, *args, **kwargs):
        if response.url.path == "/pending":
            waiting.set()
            await asyncio.Event().wait()
        async for chunk in original(response, *args, **kwargs):
            received.append(len(chunk))
            yield chunk

    monkeypatch.setattr(httpx.Response, "aiter_bytes", observing)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"x" * (7 if self.path == "/small" else 4096)
            self.send_response(200)
            if self.path == "/compressed":
                body = gzip.compress(body)
                self.send_header("Content-Encoding", "gzip")
            if self.path not in {"/unknown", "/pending"}:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        config = tmp_path / "config.yaml"
        config.write_text(yaml.safe_dump({
            "project": {"workspace": "work"}, "source": {"seeds": [url]},
            "crawl": {"concurrency": 2, "per_domain_concurrency": 2},
            "http": {"engine": "httpx_async", "allow_private_network": True, "respect_robots": False,
                     "delay_seconds": 0, "retries": 0},
            "egress": {"maximum_bytes": 1024},
        }), encoding="utf-8")
        fetcher = HTTPXAsyncFetcher(load_config(config))
        try:
            yield fetcher, received, url, waiting
        finally:
            fetcher.close()
            server.shutdown()
            thread.join(5)


@pytest.mark.parametrize("path,expected", [("/known", 7), ("/unknown", 1024), ("/compressed", 1024)])
def test_async_body_granted_before_delivery(endpoint, path, expected):
    fetcher, received, url, _ = endpoint
    fetcher.fetch(CrawlRequest(url + "/small"))
    with pytest.raises(TaskQuotaExhaustedError):
        fetcher.fetch(CrawlRequest(url + path))
    assert sum(received) == expected
    assert fetcher.egress.snapshot().response_bytes == expected
    if path == "/known":
        fetcher.fetch(CrawlRequest(url + "/small"))
        assert fetcher.egress.snapshot().response_bytes == 14


def test_response_limit_also_applies_without_task_cap(endpoint):
    fetcher, received, url, _ = endpoint
    fetcher.egress.maximum_bytes = 0
    fetcher.config.section("http")["max_response_bytes"] = 1024
    with pytest.raises(ResponseTooLargeError):
        fetcher.fetch(CrawlRequest(url + "/unknown"))
    assert sum(received) == fetcher.egress.snapshot().response_bytes == 1024


def test_last_slot_persisted_across_cancel(endpoint):
    fetcher, received, url, waiting = endpoint
    saved: list[dict[str, int]] = []
    fetcher.egress.bind_budget(None, saved.append)

    async def compete():
        pending = asyncio.create_task(fetcher.fetch_many([CrawlRequest(url + "/pending")]))
        try:
            await asyncio.wait_for(waiting.wait(), 5)
            assert saved[-1]["bytes"] == 1024
            (other,) = await asyncio.wait_for(fetcher.fetch_many([CrawlRequest(url + "/small")]), 5)
            assert isinstance(other, TaskQuotaExhaustedError)
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        assert saved[-1]["bytes"] == 1024
        assert not received
        assert fetcher.egress.snapshot().active == 0
        events = [json.loads(line) for line in fetcher.egress.audit_path.read_text(encoding="utf-8").splitlines()]
        assert [e["reserved_bytes"] for e in events if e["event"] == "body_settlement_unknown"] == [1024]
        assert not any(e["event"] == "response" for e in events)

    fetcher._ensure_loop().run_until_complete(compete())
