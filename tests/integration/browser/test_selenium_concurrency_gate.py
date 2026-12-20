"""Real Selenium concurrency/byte regression for the K12 browser contract."""
from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnicrawler.services.application_service import ApplicationService

pytestmark = pytest.mark.skipif(
    os.environ.get("OMNICRAWL_BROWSER_TESTS") != "1" or not os.environ.get("OMNICRAWL_SELENIUM_DRIVER"),
    reason="set OMNICRAWL_BROWSER_TESTS=1 and OMNICRAWL_SELENIUM_DRIVER with a Chrome binary",
)


def _task(tmp_path: Path, port: int, cap: int) -> Path:
    path = tmp_path / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "k12-selenium", "task_id": "k12-selenium", "root": ".", "workspace": "work"},
        "source": {"kind": "browser", "seeds": [f"http://127.0.0.1:{port}/doc"]},
        "http": {"allow_private_network": True, "respect_robots": True, "verify_tls": True,
                 "delay_seconds": 0, "timeout_seconds": 10, "retries": 0,
                 "selenium_watchdog_seconds": 30},
        "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                   "maximum_requests": 20, "maximum_concurrency": cap, "audit": True},
        "crawl": {"max_pages": 1, "max_depth": 0, "concurrency": 1},
        "browser": {"engine": "selenium", "headless": True, "wait_until": "load"},
        "extract": {"mode": "html", "item_selector": "article.item",
                    "fields": {"title": {"selector": "span"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }), encoding="utf-8")
    return path


class _State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.current = 0
        self.peak = 0
        self.requests: list[str] = []

    def enter(self, path: str) -> None:
        with self.lock:
            self.requests.append(path)
            self.current += 1
            self.peak = max(self.peak, self.current)

    def leave(self) -> None:
        with self.lock:
            self.current -= 1


@pytest.mark.parametrize(("cap", "status", "peak"), [
    (1, "partial_success", 0), (2, "partial_success", 1), (3, "succeeded", 2),
])
def test_real_selenium_parallel_subresources_respect_concurrency(
    tmp_path: Path, cap: int, status: str, peak: int,
):
    state = _State()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/robots.txt":
                body, mime = b"User-agent: *\nAllow: /\n", "text/plain"
            elif self.path == "/doc":
                body = (b'<!doctype html><html><head><link rel="stylesheet" href="/style1.css">'
                        b'<link rel="stylesheet" href="/style2.css"></head><body>'
                        b'<article class="item"><span>ok</span></article></body></html>')
                mime = "text/html"
            elif self.path in {"/style1.css", "/style2.css"}:
                state.enter(self.path)
                try:
                    time.sleep(0.4)
                    body, mime = b"body{color:black}", "text/css"
                finally:
                    state.leave()
            else:
                self.send_error(404)
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        path = _task(tmp_path, server.server_port, cap)
        result = ApplicationService(path).run()
        assert result["status"] == status
        assert result["records"] == 1
        assert state.peak == peak
        assert ("browser_egress_budget_blocked" in result["export"].get("delivery", {})) == (
            status == "partial_success"
        )
        audit = tmp_path / "work" / "logs" / "egress-audit.jsonl"
        rows = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
        responses = [row for row in rows if row.get("event") == "response"]
        # Every 2xx response in the controlled page is charged from the BiDi
        # response_completed event, including subresources, not just the DOM body.
        assert any(row["url"].endswith("/doc") for row in responses)
        assert any(row["url"].endswith("/style1.css") for row in responses) == (peak >= 1)
        assert any(row["url"].endswith("/style2.css") for row in responses) == (peak >= 2)
        assert all(row.get("bytes", 0) > 0 for row in responses)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
