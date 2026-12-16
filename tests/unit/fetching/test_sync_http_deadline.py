"""Real loopback HTTP deadlines without a new transport or socket mocks."""
from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.errors import TaskQuotaExhaustedError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.http_client import HTTPFetcher


class _QuietServer(ThreadingHTTPServer):
    def handle_error(self, *_args):
        # A limited client may disconnect while the fixture is still writing.
        pass


@pytest.mark.parametrize("keep_alive", [False, True])
@pytest.mark.parametrize("mode", ["headers", "body", "not-modified", "idle-only", "early-304"])
def test_synchronous_read_runtime_receipt(tmp_path, keep_alive, mode):
    hits = []
    done = threading.Event()
    ticks = 18
    step = .08
    body = b'{"values": "sample"}'
    immediate = mode == "early-304"
    not_modified = mode in {"not-modified", "early-304"}
    has_runtime = mode != "idle-only"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            hits.append(self.headers.get("If-None-Match"))
            try:
                self.send_response(304 if not_modified else 200)
                self.send_header("ETag", '"v1"')
                self.send_header("Content-Length", "0" if not_modified else str(len(body)))
                if mode in {"headers", "not-modified"}:
                    # Complete normal HTTP headers, paced over several reads.
                    self.flush_headers()
                    for i in range(ticks):
                        if done.wait(step):
                            return
                        self.send_header(f"X-Local-Sample-{i}", "pending")
                        self.flush_headers()
                self.end_headers()
                if mode in {"body", "idle-only"}:
                    for value in body:
                        self.wfile.write(bytes([value]))
                        self.wfile.flush()
                        if done.wait(step):
                            return
                elif not not_modified:
                    self.wfile.write(body)
            except OSError:
                return

        def log_message(self, *_args):
            pass

    with _QuietServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_port
            url = f"http://127.0.0.1:{port}/sample"
            workspace = tmp_path / "work"
            task = tmp_path / "task.json"
            fetcher = HTTPFetcher(AppConfig(task, tmp_path, {
                "project": {"workspace": str(workspace)},
                "http": {"allow_private_network": True, "delay_seconds": 0, "timeout_seconds": .55,
                         "retries": 1, "keep_alive": keep_alive, "verify_tls": True},
                "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port], "maximum_requests": 2,
                           "maximum_bytes": 1024, "maximum_runtime_seconds": .6 if has_runtime else 0},
            }, workspace))
            start = time.monotonic()
            request = CrawlRequest(url, headers={"If-None-Match": '"v1"'})
            if not has_runtime or immediate:
                result = fetcher.fetch(request)
                assert result.status == (304 if immediate else 200)
                assert result.body == (b"" if immediate else body)
                if not has_runtime:
                    assert time.monotonic() - start >= (len(body) - 2) * step
            else:
                with pytest.raises(TaskQuotaExhaustedError, match="网络运行时间预算"):
                    fetcher.fetch(request)
                assert time.monotonic() - start < (ticks - 3) * step
            snapshot = fetcher.egress.snapshot()
            assert hits == ['"v1"'] and snapshot.requests == 1 and snapshot.active == 0
            assert snapshot.response_bytes == (len(body) if mode in {"body", "idle-only"} else 0)
            if fetcher._pool is not None:
                fetcher._pool.close()
        finally:
            done.set()
            server.shutdown()
            thread.join(5)
