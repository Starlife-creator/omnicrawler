"""Bound slow SSE reads without changing stream event/continuity semantics."""
from __future__ import annotations

import csv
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


@pytest.mark.parametrize("source, stall", [("sse", "header"), ("sse", "event"), ("long_poll", "body")])
def test_stream_network_deadline_preserves_old_output(tmp_path, source, stall):
    robots = b"User-agent: *\nAllow: /\n"
    early = b"data: early\n\n" if source == "sse" else b'{"item":"early"}'
    first_frame = b"data: buffered\n\n" if stall == "event" else b""
    late = b"data: late\n\n" if source == "sse" else b'{"item":"late"}'
    calls: list[float] = []
    business: dict[int, dict] = {}
    observed = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 8

        def peer_closed_by(self, limit):
            readable, _, _ = select.select([self.connection], [], [], max(0, limit - time.monotonic()))
            return bool(readable and not self.connection.recv(1, socket.MSG_PEEK))

        def do_GET(self):
            self.close_connection = True
            if self.path == "/robots.txt":
                self.headers_for(robots, "text/plain")
                self.wfile.write(robots)
                return
            calls.append(time.monotonic())
            content_type = "text/event-stream" if source == "sse" else "application/json"
            if len(calls) == 1:
                self.headers_for(early, content_type)
                self.wfile.write(early)
                return
            started = time.monotonic()
            state = {"closed": False, "sent": 0, "elapsed": 0.0}
            business[len(calls)] = state
            try:
                if stall != "header":
                    self.headers_for(first_frame + late, content_type)
                    self.wfile.write(first_frame)
                    self.wfile.flush()
                    state["sent"] += len(first_frame)
                if stall == "event":
                    # A complete event is already in the collector's memory.
                    # Keep the following line active without finishing it.
                    for index, byte in enumerate(late):
                        if self.peer_closed_by(started + (index + 1) * 3.3 / len(late)):
                            state["closed"] = True
                            break
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        state["sent"] += 1
                elif self.peer_closed_by(started + 3.3):
                    state["closed"] = True
                else:
                    if stall == "header":
                        self.headers_for(late, content_type)
                    self.wfile.write(late)
                    self.wfile.flush()
                    state["sent"] += len(late)
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
                state["closed"] = True
            finally:
                state["elapsed"] = time.monotonic() - started
                observed.set()

        def headers_for(self, body, content_type):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()

        def log_message(self, *args):
            pass

    source_path = Path(__file__).resolve().parents[3] / "src"
    task = tmp_path / "task.json"
    work = tmp_path / "work"

    def cli(*args):
        start = time.monotonic()
        process = subprocess.run(
            [sys.executable, "-m", "omnicrawler.cli", "--json", *args, "-c", str(task)],
            capture_output=True, text=True, encoding="utf-8", timeout=25,
            cwd=tmp_path, env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(source_path)},
        )
        assert process.stdout, process.stderr
        envelope = json.loads(process.stdout)
        assert envelope["exit_code"] == process.returncode
        return process.returncode, time.monotonic() - start, envelope

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        config = {
            "project": {"name": "stream", "task_id": "feed", "workspace": "work"},
            "source": {"kind": source, "seeds": [f"http://127.0.0.1:{port}/feed"],
                       "max_messages": 3, "duration_seconds": 20},
            "http": {"engine": "urllib", "allow_private_network": True, "respect_robots": True,
                     "timeout_seconds": 8, "delay_seconds": 0, "retries": 3},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                       "maximum_runtime_seconds": 2, "maximum_requests": 8, "maximum_bytes": 1024},
            "crawl": {"max_pages": 4, "concurrency": 1},
            "extract": {"mode": "json", "item_path": "$"},
            "outputs": {"csv": True, "jsonl": True, "xlsx": False},
        }
        task.write_text(json.dumps(config), encoding="utf-8")
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            code, first_wall, envelope = cli("run", "--max-pages", "1")
            assert code == 0, envelope
            old = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (work / "output").iterdir() if p.is_file()}
            assert work / "output" / "records.csv" in old and len(calls) == 1
            code, wall, envelope = cli("resume")
            assert observed.wait(2), (calls, envelope)
            print(json.dumps({"source": source, "stall": stall, "initial_cli_wall": first_wall,
                              "timed_cli_wall": wall, "timed_peer": business[2]}))
            assert business[2]["closed"] and business[2]["elapsed"] < 2.25, business[2]
            assert code == 1 and len(calls) == 2
            if stall == "event":
                assert len(first_frame) <= business[2]["sent"] < len(first_frame + late)
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == before for p, before in old.items())
            with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                run_id, status = db.execute("SELECT run_id,status FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
                assert status == "failed"
                for table in ("records", "responses"):
                    assert db.execute(f"SELECT count(*) FROM {table} WHERE run_id=?", (run_id,)).fetchone() == (0,)
                receipt = json.loads(db.execute(
                    "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='egress_budget' "
                    "AND idempotency_key='task' AND status='succeeded'", (run_id,),
                ).fetchone()[0])
                assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
                assert receipt["requests"] == 4
                expected = 1024 if stall == "event" else 2 * len(robots) + len(early) + (len(late) if stall == "body" else 0)
                assert receipt["bytes"] == expected
            audit = [json.loads(line) for line in (work / "logs" / "egress-audit.jsonl").read_text("utf-8").splitlines()]
            assert sum(line["event"] == "read_deadline_exceeded" for line in audit) == 1
            code, _, _ = cli("resume")
            assert code != 0 and len(calls) == 2
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == before for p, before in old.items())

            # The failed stream receipt is not an event cursor; verify opt-out
            # in a separate workspace, not by forcing replay of unknown events.
            config["egress"]["maximum_runtime_seconds"] = 0
            config["project"]["workspace"] = "fresh"
            config["project"]["task_id"] = "opt-out"
            task.write_text(json.dumps(config), encoding="utf-8")
            observed.clear()
            code, wall, envelope = cli("run", "--max-pages", "2" if stall == "event" else "1")
            assert code == 0, envelope
            assert observed.wait(2)
            print(json.dumps({"source": source, "opt_out_peer": business[3], "opt_out_cli_wall": wall,
                              "timed_receipt": receipt}))
            assert not business[3]["closed"] and business[3]["elapsed"] >= 3
            assert business[3]["sent"] == len(first_frame + late)
            output = tmp_path / "fresh" / "output"
            csv_rows = list(csv.DictReader((output / "records.csv").read_text("utf-8-sig").splitlines()))
            jsonl = [json.loads(row) for row in (output / "records.jsonl").read_text("utf-8").splitlines()]
            key = "data" if source == "sse" else "item"
            expect = ["buffered", "late"] if stall == "event" else ["late"]
            assert [row[key] for row in csv_rows] == [row["data"][key] for row in jsonl] == expect
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == before for p, before in old.items())
        finally:
            server.shutdown()
            thread.join(5)
