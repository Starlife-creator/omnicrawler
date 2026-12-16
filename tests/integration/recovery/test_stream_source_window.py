"""Real CLI verification of the source observation window, independent of egress time."""
from __future__ import annotations

import csv
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


@contextmanager
def feed(source, schedule):
    calls = []
    robots = b"User-agent: *\nAllow: /\n"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 5

        def do_GET(self):
            if self.path == "/robots.txt":
                self.reply(robots, "text/plain", b"", 0)
                return
            index = len(calls)
            calls.append(self.path)
            frames, pause = schedule[index]
            if source == "sse":
                body = b"".join(f"data: {value}\n\n".encode() for value in frames)
                prefix = body[:-1]
                suffix = body[-1:]
                self.reply(suffix, "text/event-stream", prefix, pause)
            else:
                self.reply(json.dumps({"item": frames[0]}).encode(), "application/json", b"", pause)

        def reply(self, suffix, mime, prefix, pause):
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Connection", "close")
            self.send_header("Content-Length", str(len(prefix + suffix)))
            self.end_headers()
            self.wfile.write(prefix)
            self.wfile.flush()
            time.sleep(pause)
            self.wfile.write(suffix)
            self.wfile.flush()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port, calls
        finally:
            server.shutdown()
            thread.join(5)


def config_for(port, kind):
    return {
        "project": {"name": "window", "task_id": "window", "workspace": "work"},
        "source": {"kind": kind, "seeds": [f"http://127.0.0.1:{port}/feed"],
                   "max_messages": 3, "duration_seconds": 0.7},
        "http": {"engine": "urllib", "allow_private_network": True, "respect_robots": True,
                 "timeout_seconds": 3, "delay_seconds": 0, "retries": 0},
        "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                   "maximum_runtime_seconds": 0, "maximum_requests": 8, "maximum_bytes": 1024},
        "crawl": {"max_pages": 3, "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$"},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }


def cli(task, *command):
    source = Path(__file__).resolve().parents[3] / "src"
    start = time.monotonic()
    process = subprocess.run(
        [sys.executable, "-m", "omnicrawler.cli", "--json", *command, "-c", str(task)],
        capture_output=True, encoding="utf-8", timeout=25, cwd=task.parent,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(source)},
    )
    assert process.stdout, process.stderr
    envelope = json.loads(process.stdout)
    assert envelope["exit_code"] == process.returncode
    return process.returncode, time.monotonic() - start, envelope


def state(workspace):
    with closing(sqlite3.connect((workspace / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        saved = []
        for run, status, raw in db.execute("SELECT run_id,status,summary_json FROM runs ORDER BY started_at"):
            records = [json.loads(row) for row, in db.execute("SELECT data_json FROM records WHERE run_id=?", (run,))]
            responses, = db.execute("SELECT count(*) FROM responses WHERE run_id=?", (run,)).fetchone()
            staged, = db.execute("SELECT count(*) FROM stage_checkpoints WHERE run_id=? AND stage='stream_event'", (run,)).fetchone()
            receipt = json.loads(db.execute(
                "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='egress_budget' AND idempotency_key='task'",
                (run,),
            ).fetchone()[0])
            saved.append((status, json.loads(raw), records, responses, staged, receipt))
        return saved


def delivered(workspace, source):
    folder = workspace / "output"
    csv_records = list(csv.DictReader((folder / "records.csv").read_text("utf-8-sig").splitlines()))
    jsonl = [json.loads(row)["data"] for row in (folder / "records.jsonl").read_text("utf-8").splitlines()]
    key = "data" if source == "sse" else "item"
    assert [row[key] for row in csv_records] == [row[key] for row in jsonl]
    return jsonl


@pytest.mark.parametrize("source", ["sse", "long_poll"])
def test_expired_stream_source_window_preserves_verified_delivery(tmp_path, source):
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    with feed(source, [(["early"], 0.05), (["late"], 0.9), (["late"], 0.9), (["default"], 0.9)]) as (port, calls):
        cfg = config_for(port, source)
        task.write_text(json.dumps(cfg), encoding="utf-8")
        code, _, result = cli(task, "run", "--max-pages", "1")
        assert code == 0, result
        original = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (work / "output").iterdir() if p.is_file()}
        prior, = state(work)
        assert delivered(work, source) == prior[2] and len(prior[2]) == 1
        assert prior[1]["stream_budget"]["cumulative_events"] == 1

        code, wall, result = cli(task, "resume", "--strict")
        assert code == 1, result
        assert len(calls) == 2
        _, late = state(work)
        print(json.dumps({"source": source, "empty_resume_wall": wall, "source_window": late[1]["stream_budget"],
                          "receipt": late[-1], "late_records": late[2], "late_responses": late[3]}))
        assert late[0] == "partial_success" and late[2:5] == ([], 0, 0)
        assert late[1]["export"]["delivery_outcome"] == {"status": "not_published", "reason": "stream_window_expired"}
        assert late[1]["stream_budget"]["cumulative_events"] == 1
        assert late[1]["stream_budget"]["processed_events"] == 0 and late[1]["stream_budget"]["deadline_reached"]
        assert late[1]["stream_budget"]["cumulative_seconds"] > cfg["source"]["duration_seconds"]
        assert late[-1]["requests"] == 4 and late[-1]["bytes"] > prior[-1]["bytes"]
        assert all((p.read_bytes(), p.stat().st_mtime_ns) == item for p, item in original.items())
        code, _, _ = cli(task, "resume")
        assert code != 0 and len(calls) == 2 and len(state(work)) == 2

        code, _, result = cli(task, "run", "--max-pages", "1", "--strict")
        assert code == 1, result
        restarted = state(work)[-1]
        assert restarted[1]["stream_budget"]["cumulative_events"] == 0
        assert restarted[1]["export"]["delivery_outcome"]["reason"] == "stream_window_expired"
        assert all((p.read_bytes(), p.stat().st_mtime_ns) == item for p, item in original.items())

        # No fake zero-duration opt-out: the default window accepts the
        # identical delay; the independent egress timer stays disabled.
        del cfg["source"]["duration_seconds"]
        cfg["project"].update(workspace="fresh", task_id="default")
        task.write_text(json.dumps(cfg), encoding="utf-8")
        code, _, result = cli(task, "run", "--max-pages", "1")
        assert code == 0, result
        fresh, = state(tmp_path / "fresh")
        assert delivered(tmp_path / "fresh", source) == fresh[2] and len(fresh[2]) == 1
        assert fresh[1]["stream_budget"]["cumulative_events"] == 1 and not fresh[1]["stream_budget"]["deadline_reached"]


@pytest.mark.parametrize("source", ["sse", "long_poll"])
def test_completed_frames_survive_later_late_observation(tmp_path, source):
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    schedule = [(["early", "late"], 0.9)] if source == "sse" else [(["early"], 0.05), (["late"], 0.9)]
    with feed(source, schedule) as (port, calls):
        cfg = config_for(port, source)
        task.write_text(json.dumps(cfg), encoding="utf-8")
        code, wall, outcome = cli(task, "run", "--max-pages", "2")
        assert code == 0, outcome
        receipt, = state(work)
        key = "data" if source == "sse" else "item"
        print(json.dumps({"source": source, "mixed_wall": wall, "events": receipt[1]["stream_budget"],
                          "records": receipt[2], "receipt": receipt[-1]}))
        assert receipt[0] == "partial_success"
        assert receipt[1]["stream_budget"]["processed_events"] == receipt[1]["stream_budget"]["cumulative_events"] == 1
        assert receipt[1]["stream_budget"]["deadline_reached"] and len(calls) == len(schedule)
        assert receipt[2] == delivered(work, source) == [{key: "early"}]
        assert receipt[3] == int(source == "long_poll") and receipt[4] == 1
