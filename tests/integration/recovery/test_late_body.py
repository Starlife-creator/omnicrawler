"""A response already billed by the broker is not necessarily an on-time result."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from omnicrawler.services.application_service import ApplicationService


@pytest.mark.parametrize("engine, keep_alive", [("urllib", False), ("urllib", True), ("httpx_async", False)])
def test_late_body_is_charged_but_cannot_replace_a_verified_delivery(tmp_path, engine, keep_alive):
    if engine == "httpx_async":
        pytest.importorskip("httpx")
    calls = []
    robots = b"User-agent: *\nAllow: /\n"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 5

        def do_GET(self):
            calls.append(self.path)
            body = robots if self.path == "/robots.txt" else json.dumps({"item": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain" if self.path == "/robots.txt" else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.path == "/late" and calls.count("/late") == 1:
                time.sleep(1.65)
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    task = tmp_path / "task.json"
    work = tmp_path / "work"
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        base = f"http://127.0.0.1:{port}"
        config = {
            "project": {"name": "late", "workspace": "work", "task_id": "timed"},
            "source": {"kind": "rest", "seeds": [base + "/first", base + "/late"]},
            "http": {"engine": engine, "keep_alive": keep_alive, "allow_private_network": True,
                     "respect_robots": True, "retries": 0, "delay_seconds": 0, "timeout_seconds": 6},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                       "maximum_requests": 6, "maximum_runtime_seconds": 1},
            "crawl": {"concurrency": 1, "max_pages": 2, "max_requests": 6},
            "extract": {"mode": "json", "item_path": "$"},
            "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        }
        task.write_text(json.dumps(config), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            first = ApplicationService(task).run(max_pages=1)
            assert first["status"] == "succeeded"
            output = work / "output"
            old = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.iterdir() if p.is_file()}
            assert output / "records.csv" in old
            late = ApplicationService(task).run(resume=True)
            assert calls == ["/robots.txt", "/first", "/robots.txt", "/late"]
            assert late["status"] == "failed"
            assert late["export"]["delivery_outcome"] == {"status": "not_published", "reason": "egress_limit"}
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == data for p, data in old.items())
            with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as conn:
                params = (late["run_id"],)
                assert conn.execute("SELECT count(*) FROM records WHERE run_id=?", params).fetchone() == (0,)
                assert conn.execute("SELECT count(*) FROM responses WHERE run_id=?", params).fetchone() == (0,)
                assert conn.execute("SELECT status FROM frontier WHERE url=?", (base + "/late",)).fetchone() == ("pending",)
                receipt = json.loads(conn.execute(
                    "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='egress_budget' "
                    "AND idempotency_key='task' AND status='succeeded'", params,
                ).fetchone()[0])
                assert receipt["requests"] == 4
                assert receipt["bytes"] == 2 * len(robots) + len(b'{"item": "/first"}{"item": "/late"}')
            config["egress"]["maximum_runtime_seconds"] = 6
            task.write_text(json.dumps(config), encoding="utf-8")
            retry = ApplicationService(task).run(resume=True)
            assert retry["status"] == "succeeded"
            assert calls == ["/robots.txt", "/first", "/robots.txt", "/late", "/robots.txt", "/late"]
            assert json.loads((output / "records.jsonl").read_bytes())["data"] == {"item": "/late"}
        finally:
            server.shutdown()
            thread.join(5)
