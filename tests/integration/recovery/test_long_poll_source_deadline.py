"""A single native long poll can stop its pinned read at the source window."""
from __future__ import annotations

import json
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from .test_stream_source_window import cli, config_for, delivered, state


@pytest.mark.parametrize("mode", ["source", "default", "egress", "idle"])
def test_long_poll_source_read_deadline(tmp_path, mode):
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    robots = b"User-agent: *\nAllow: /\n"
    timely = b'{"item":"before"}'
    late = b'{"item":"late"}'
    peer_done = threading.Event()
    calls = []
    peer = {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/robots.txt":
                self.begin(robots, "text/plain")
                self.wfile.write(robots)
                return
            calls.append(self.path)
            if len(calls) == 1:
                self.begin(timely, "application/json")
                self.wfile.write(timely)
                return

            start = time.monotonic()
            peer.update(closed=False, tail_sent=False)
            self.begin(late, "application/json")
            try:
                self.wfile.write(late[:4])
                self.wfile.flush()
                readable, _, _ = select.select([self.connection], [], [], 2.55)
                if readable and not self.connection.recv(1, socket.MSG_PEEK):
                    peer["closed"] = True
                else:
                    self.wfile.write(late[4:])
                    self.wfile.flush()
                    peer["tail_sent"] = True
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                peer["closed"] = True
            finally:
                peer["wait_seconds"] = time.monotonic() - start
                peer_done.set()

        def begin(self, body, mime):
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        config = config_for(server.server_port, "long_poll")
        config["http"].update(timeout_seconds=6, keep_alive=False, retries=0)
        config["source"]["duration_seconds"] = 1.35
        if mode == "default":
            del config["source"]["duration_seconds"]
        elif mode == "egress":
            config["source"]["duration_seconds"] = 5
            config["egress"]["maximum_runtime_seconds"] = 1.35
        elif mode == "idle":
            config["source"]["duration_seconds"] = 4
            config["http"]["timeout_seconds"] = 0.55
        task.write_text(json.dumps(config), encoding="utf-8")
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            code, _, _ = cli(task, "run", "--max-pages", "1")
            assert code == 0
            old = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (work / "output").iterdir() if p.is_file()}
            assert delivered(work, "long_poll") == [{"item": "before"}]
            strict = () if mode == "default" else ("--strict",)
            code, elapsed, envelope = cli(task, "resume", "--max-pages", "1", *strict)
            assert peer_done.wait(2) and calls == ["/feed", "/feed"]
            b_status, b_summary, b_rows, b_responses, b_events, budget = state(work)[-1]
            audits = [json.loads(x) for x in (work / "logs" / "egress-audit.jsonl").read_text("utf-8").splitlines()]
            unknown = sum(x["event"] == "body_settlement_unknown" for x in audits)
            broker_timeout = sum(x["event"] == "read_deadline_exceeded" for x in audits)
            print(json.dumps({"mode": mode, "peer": peer, "cli_seconds": elapsed, "rows": b_rows, "status": b_status,
                              "application_budget": budget, "unknown_grants": unknown, "broker_timeouts": broker_timeout}))
            assert budget["requests"] == 4 and budget["bytes"] == len(robots) * 2 + len(timely) + len(late)
            if mode == "default":
                assert code == 0 and not peer["closed"] and peer["tail_sent"]
                assert b_rows == delivered(work, "long_poll") == [{"item": "late"}]
                assert (unknown, broker_timeout) == (0, 0)
                return

            assert code == 1 and peer["closed"] and not peer["tail_sent"] and peer["wait_seconds"] < 1.90
            assert (b_rows, b_responses, b_events) == ([], 0, 0)
            assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (work / "output").iterdir() if p.is_file()} == old
            assert (unknown, broker_timeout) == (1, int(mode == "egress"))
            if mode == "source":
                assert b_status == "partial_success" and b_summary["stream_budget"]["deadline_reached"]
                assert b_summary["export"]["delivery_outcome"] == {"status": "not_published", "reason": "stream_window_expired"}
            else:
                assert b_status == "failed" and "stream_budget" not in b_summary, envelope
        finally:
            server.shutdown()
            worker.join(4)
