"""Measure real in-flight HTTPX cancellation from owned loopback, via separate CLI processes."""
from __future__ import annotations

import json
import os
import select
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


@pytest.mark.parametrize("stall", ["headers", "trickle"])
def test_httpx_deadline_closes_before_server_finishes_and_preserves_delivery(tmp_path, stall):
    pytest.importorskip("httpx")
    calls = []
    observed = {}
    stopped = threading.Event()
    robots = b"User-agent: *\nAllow: /\n"
    early = b'{"item": "early"}'
    slow = b'{"item": "slow"}'
    delay = 3.4

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 8

        def closed_by(self, deadline):
            readable, _, _ = select.select([self.connection], [], [], max(0, deadline - time.monotonic()))
            return bool(readable and not self.connection.recv(1, socket.MSG_PEEK))

        def do_GET(self):
            calls.append(self.path)
            if self.path == "/robots.txt":
                self.reply(robots, "text/plain")
            elif self.path == "/first":
                self.reply(early)
            else:
                timing = {"start": time.monotonic(), "sent": 0, "closed": False}
                observed[calls.count("/stall")] = timing
                try:
                    if stall == "headers":
                        timing["closed"] = self.closed_by(timing["start"] + delay)
                        if not timing["closed"]:
                            self.reply(slow)
                            timing["sent"] = len(slow)
                    else:
                        self.headers_for(slow)
                        for index, byte in enumerate(slow):
                            self.wfile.write(bytes([byte]))
                            self.wfile.flush()
                            timing["sent"] += 1
                            if index + 1 < len(slow) and self.closed_by(
                                timing["start"] + delay * (index + 1) / (len(slow) - 1)
                            ):
                                timing["closed"] = True
                                break
                except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                    timing["closed"] = True
                finally:
                    self.close_connection = True
                    timing["elapsed"] = time.monotonic() - timing["start"]
                    stopped.set()

        def headers_for(self, body, content_type="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def reply(self, body, content_type="application/json"):
            self.headers_for(body, content_type)
            self.wfile.write(body)
            self.wfile.flush()

        def log_message(self, *args):
            pass

    source = Path(__file__).resolve().parents[3] / "src"
    task = tmp_path / "task.json"
    work = tmp_path / "work"

    def cli(*arguments):
        started = time.monotonic()
        proc = subprocess.run(
            [sys.executable, "-m", "omnicrawler.cli", "--json", *arguments, "-c", str(task)],
            env={**os.environ, "PYTHONPATH": str(source), "PYTHONIOENCODING": "utf-8"},
            cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=25, check=False,
        )
        assert proc.stdout, proc.stderr
        envelope = json.loads(proc.stdout)
        assert envelope["exit_code"] == proc.returncode
        return proc.returncode, envelope, time.monotonic() - started

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        base = f"http://127.0.0.1:{port}"
        config = {
            "project": {"name": "async-deadline", "workspace": "work", "task_id": "timed"},
            "source": {"kind": "rest", "seeds": [base + "/first", base + "/stall"]},
            "http": {"engine": "httpx_async", "allow_private_network": True, "respect_robots": True,
                     "retries": 3, "delay_seconds": 0, "timeout_seconds": 8},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                       "maximum_requests": 6, "maximum_bytes": 1024, "maximum_runtime_seconds": 2},
            "crawl": {"concurrency": 1, "max_pages": 2, "max_requests": 6},
            "extract": {"mode": "json", "item_path": "$"},
            "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        }
        task.write_text(json.dumps(config), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            code, first, first_wall = cli("run", "--max-pages", "1")
            assert code == 0, first
            output = work / "output"
            old = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.iterdir() if p.is_file()}
            assert output / "records.csv" in old
            code, late, late_wall = cli("resume", "--strict")
            assert stopped.wait(2), (calls, late)
            stop = observed[1]
            print(json.dumps({"stall": stall, "normal_cli": first_wall, "canceled_cli": late_wall, "canceled_peer": stop}))
            assert stop["closed"] and stop["elapsed"] < 2.3, stop
            assert code == 1, late
            assert stop["sent"] == 0 if stall == "headers" else 0 < stop["sent"] < len(slow)
            assert calls == ["/robots.txt", "/first", "/robots.txt", "/stall"]
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == data for p, data in old.items())
            with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
                late_id, status, summary = db.execute(
                    "SELECT run_id,status,summary_json FROM runs ORDER BY started_at DESC LIMIT 1",
                ).fetchone()
                assert status == "failed", late
                assert json.loads(summary)["export"]["delivery_outcome"] == {
                    "status": "not_published", "reason": "egress_limit",
                }
                assert db.execute("SELECT count(*) FROM records WHERE run_id=?", (late_id,)).fetchone() == (0,)
                assert db.execute("SELECT count(*) FROM responses WHERE run_id=?", (late_id,)).fetchone() == (0,)
                assert db.execute("SELECT status FROM frontier WHERE url=?", (base + "/stall",)).fetchone() == ("pending",)
                receipt = json.loads(db.execute(
                    "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='egress_budget' "
                    "AND idempotency_key='task' AND status='succeeded'", (late_id,),
                ).fetchone()[0])
            assert receipt["requests"] == 4
            # After cancellation in a body read, settling exactly how many
            # decoded bytes reached the client is not possible. Keep the grant.
            reserved = 0 if stall == "headers" else len(slow)
            assert receipt["bytes"] == 2 * len(robots) + len(early) + reserved
            audit = [json.loads(line) for line in (work / "logs" / "egress-audit.jsonl").read_text("utf-8").splitlines()]
            assert sum(row["event"] == "read_deadline_exceeded" for row in audit) == 1
            assert sum(row["event"] == "body_settlement_unknown" for row in audit) == int(stall == "trickle")

            stopped.clear()
            config["egress"]["maximum_runtime_seconds"] = 0
            task.write_text(json.dumps(config), encoding="utf-8")
            code, resumed, resumed_wall = cli("resume")
            assert code == 0, resumed
            assert stopped.wait(2)
            complete = observed[2]
            print(json.dumps({"stall": stall, "optout_cli": resumed_wall, "optout_peer": complete, "receipt": receipt}))
            assert not complete["closed"] and complete["elapsed"] >= 3
            assert complete["sent"] == len(slow)
            assert calls == ["/robots.txt", "/first", "/robots.txt", "/stall", "/robots.txt", "/stall"]
            assert json.loads((output / "records.jsonl").read_bytes())["data"] == {"item": "slow"}
            with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                retry_id, = db.execute(
                    "SELECT run_id FROM runs WHERE status='succeeded' ORDER BY started_at DESC LIMIT 1",
                ).fetchone()
                settled = json.loads(db.execute(
                    "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='egress_budget' "
                    "AND idempotency_key='task' AND status='succeeded'", (retry_id,),
                ).fetchone()[0])
            assert settled["requests"] == 6
            assert settled["bytes"] == receipt["bytes"] + len(robots) + len(slow)
        finally:
            server.shutdown()
            thread.join(5)
