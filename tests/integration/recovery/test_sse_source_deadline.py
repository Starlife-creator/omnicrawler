"""A finite SSE observation window bounds its own blocking read, not only admission."""
from __future__ import annotations

import json
import select
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from .test_stream_source_window import cli, config_for, delivered, state


@pytest.mark.parametrize("mode", ["empty", "early", "egress-first", "default-source"])
def test_sse_source_deadline_at_peer(tmp_path, mode):
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    robots = b"User-agent: *\nAllow: /\n"
    old_frame = b"data: old\n\n"
    ready_frame = b"data: early\n\n"
    late_prefix = b"data: late\n"
    stages: list[dict[str, Any]] = []
    peer_done = threading.Event()
    delay = 2.6

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            self.close_connection = True
            if self.path == "/robots.txt":
                self.reply(robots, "text/plain")
                return
            if not stages:
                stages.append({"initial": True})
                self.reply(old_frame, "text/event-stream")
                return
            initial = ready_frame + late_prefix if mode in {"early", "egress-first"} else late_prefix
            started = time.monotonic()
            observed: dict[str, Any] = {"closed_by_peer": False, "delimiter_sent": False}
            stages.append(observed)
            self.headers_for(initial + b"\n", "text/event-stream")
            try:
                self.wfile.write(initial)
                self.wfile.flush()
                readable, _, _ = select.select([self.connection], [], [], delay)
                if readable and not self.connection.recv(1, socket.MSG_PEEK):
                    observed["closed_by_peer"] = True
                else:
                    self.wfile.write(b"\n")
                    self.wfile.flush()
                    observed["delimiter_sent"] = True
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                observed["closed_by_peer"] = True
            finally:
                observed["blocked_read_seconds"] = time.monotonic() - started
                peer_done.set()

        def reply(self, body, mime):
            self.headers_for(body, mime)
            self.wfile.write(body)

        def headers_for(self, body, mime):
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        config = config_for(server.server_port, "sse")
        config["http"]["timeout_seconds"] = 6
        config["egress"]["maximum_bytes"] = (0 if mode in {"early", "default-source"}
                                               else 8192 if mode == "empty" else 4096)
        config["source"]["duration_seconds"] = 5 if mode == "egress-first" else 1.30
        config["egress"]["maximum_runtime_seconds"] = 1.25 if mode == "egress-first" else 0
        if mode == "default-source":
            del config["source"]["duration_seconds"]
        task.write_text(json.dumps(config), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            code, _, outcome = cli(task, "run", "--max-pages", "1")
            assert code == 0, outcome
            assert delivered(work, "sse") == [{"data": "old"}]
            old = {file: (file.read_bytes(), file.stat().st_mtime_ns)
                   for file in (work / "output").iterdir() if file.is_file()}
            code, wall, outcome = cli(task, "resume")
            assert peer_done.wait(2) and len(stages) == 2
            result = state(work)[-1]
            peer = stages[-1]
            received = result[-1]
            print(json.dumps({"mode": mode, "peer": peer, "elapsed_cli": wall, "status": result[0],
                              "records": result[2], "budget": received, "window": result[1].get("stream_budget")}))
            if mode == "default-source":
                assert code == 0, outcome
                assert not peer["closed_by_peer"] and peer["delimiter_sent"]
                assert delivered(work, "sse") == result[2] == [{"data": "late"}]
                return
            assert peer["closed_by_peer"] and not peer["delimiter_sent"] and peer["blocked_read_seconds"] < 1.85, peer
            configured_bytes = config["egress"]["maximum_bytes"]
            assert received["requests"] == 4 and (configured_bytes == 0 or received["bytes"] <= configured_bytes)
            audit = [json.loads(line) for line in (work / "logs" / "egress-audit.jsonl").read_text("utf-8").splitlines()]
            assert sum(event["event"] == "read_deadline_exceeded" for event in audit) == int(mode == "egress-first")
            assert sum(event["event"] == "body_settlement_unknown" for event in audit) == int(mode != "early")
            if mode == "egress-first":
                assert code == 1 and result[0] == "failed", outcome
                assert result[2] == [] and "stream_budget" not in result[1]
                assert received["bytes"] == 4096
            else:
                status, summary, records, _, staged, _ = result
                assert code == 0 and status == "partial_success" and summary["stream_budget"]["deadline_reached"], outcome
                if mode == "early":
                    assert records == delivered(work, "sse") == [{"data": "early"}] and staged == 1
                    # No fake debit for the unseen delimiter; count complete application lines.
                    expected = 2 * len(robots) + len(old_frame + ready_frame + late_prefix)
                    assert received["bytes"] == expected
                else:
                    assert records == [] and staged == 0 and received["bytes"] == 8192
                    assert summary["export"]["delivery_outcome"] == {"status": "not_published", "reason": "stream_window_expired"}
            if mode in {"empty", "egress-first"}:
                assert {file: (file.read_bytes(), file.stat().st_mtime_ns)
                        for file in (work / "output").iterdir() if file.is_file()} == old
        finally:
            server.shutdown()
            thread.join(5)
