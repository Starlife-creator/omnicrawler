"""Real Chromium regression for the K12 browser concurrency lease contract."""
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
    os.environ.get("OMNICRAWL_BROWSER_TESTS") != "1",
    reason="set OMNICRAWL_BROWSER_TESTS=1 after installing Playwright Chromium",
)


def _task(tmp_path: Path, port: int, cap: int, seed_suffix: str = "") -> Path:
    path = tmp_path / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "k12-real", "task_id": "k12-real", "root": ".", "workspace": "work"},
        "source": {"kind": "browser", "seeds": [f"http://127.0.0.1:{port}/doc{seed_suffix}"]},
        "http": {"allow_private_network": True, "respect_robots": True, "verify_tls": True,
                 "delay_seconds": 0, "timeout_seconds": 5, "retries": 0},
        "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                   "maximum_requests": 20, "maximum_concurrency": cap},
        "crawl": {"max_pages": 1, "max_depth": 0, "concurrency": 1},
        "browser": {"engine": "playwright", "headless": True, "wait_until": "load",
                    "pool_size": 1, "stealth_level": "off", "persist_profile": False},
        "session": {"persist_cookies": False},
        "extract": {"mode": "html", "item_selector": "article.item", "fields": {"title": {"selector": "span"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }, indent=2), encoding="utf-8")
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


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.mark.parametrize(("cap", "status", "peak"), [(1, "partial_success", 0), (2, "partial_success", 1), (3, "succeeded", 2)])
def test_real_browser_parallel_stylesheets_respect_concurrency(tmp_path: Path, cap: int, status: str, peak: int):
    state = _State()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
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
                    time.sleep(0.35)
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

    server, thread = _serve(Handler)
    try:
        path = _task(tmp_path, server.server_port, cap)
        result = ApplicationService(path).run()
        assert result["status"] == status
        assert result["records"] == 1
        assert state.peak == peak
        assert ("browser_egress_budget_blocked" in result["export"].get("delivery", {})) == (status == "partial_success")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_real_browser_redirected_iframe_keeps_lease_until_target_finishes(tmp_path: Path):
    state = _State()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                body, mime = b"User-agent: *\nAllow: /\n", "text/plain"
            elif self.path == "/doc":
                body = (b'<!doctype html><html><body><article class="item"><span>ok</span></article>'
                        b'<iframe src="/frame-start"></iframe>'
                        b'<script>setTimeout(function(){fetch("/slow").catch(function(){});}, 400);</script>'
                        b'</body></html>')
                mime = "text/html"
            elif self.path == "/frame-start":
                self.send_response(302)
                self.send_header("Location", "/frame-target")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            elif self.path == "/frame-target":
                state.enter(self.path)
                try:
                    time.sleep(1.0)
                    body, mime = b'<article class="item"><span>frame</span></article>', "text/html"
                finally:
                    state.leave()
            elif self.path == "/slow":
                state.enter(self.path)
                try:
                    time.sleep(0.25)
                    body, mime = b"{}", "application/json"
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

    server, thread = _serve(Handler)
    try:
        path = _task(tmp_path, server.server_port, 2)
        result = ApplicationService(path).run()
        assert result["status"] == "partial_success"
        assert result["records"] == 1
        assert state.peak == 1
        assert "/frame-target" in state.requests and "/slow" not in state.requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_real_browser_fragment_seed_uses_main_frame_seat(tmp_path: Path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/robots.txt":
                body, mime = b"User-agent: *\nAllow: /\n", "text/plain"
            elif self.path == "/doc":
                body = b'<!doctype html><html><body><article class="item"><span>fragment</span></article></body></html>'
                mime = "text/html"
            else:
                self.send_error(404)
                return
            try:
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except OSError:
                pass

        def log_message(self, *_args):
            pass

    server, thread = _serve(Handler)
    try:
        path = _task(tmp_path, server.server_port, 1, "#section")
        result = ApplicationService(path).run()
        assert result["status"] == "succeeded"
        assert result["records"] == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)

