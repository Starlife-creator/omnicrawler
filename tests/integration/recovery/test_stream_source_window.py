"""Real CLI verification of the source observation window, independent of egress time."""
from __future__ import annotations

import csv
import json
import os
import socket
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
    calls: list[str] = []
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
                 "timeout_seconds": 10, "delay_seconds": 0, "retries": 0},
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
        capture_output=True, encoding="utf-8", timeout=60, cwd=task.parent,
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


_NATIVE_SSE_HEADER = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
_NATIVE_SSE_COMPLETE = b"data: old\n\n"


def _fixed_sse(body: bytes, declared: int | None = None) -> bytes:
    size = len(body) if declared is None else declared
    return _NATIVE_SSE_HEADER + b"Content-Length: " + str(size).encode() + b"\r\n\r\n" + body


def _chunked_sse(chunks: bytes) -> bytes:
    return _NATIVE_SSE_HEADER + b"Transfer-Encoding: chunked\r\n\r\n" + chunks


@contextmanager
def _direct_native_feed(monkeypatch, packets: list[bytes]):
    calls: list[str] = []
    robots = b"User-agent: *\nAllow: /\n"

    class Handler(BaseHTTPRequestHandler):
        timeout = 3

        def do_GET(self):
            calls.append(self.path)
            self.close_connection = True
            if self.path == "/robots.txt":
                reply = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(robots)).encode() + b"\r\n\r\n" + robots
            elif self.path == "/feed" and packets:
                reply = packets.pop(0)
            else:
                reply = b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n"
            try:
                self.connection.sendall(reply)
            except (BrokenPipeError, ConnectionResetError):
                pass  # A bounded client can stop reading its owned response early.

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        connect = socket.create_connection

        def only_fixture(address, *args, **kwargs):
            assert address == ("127.0.0.1", port), "fixture forbids any other outbound socket"
            return connect(address, *args, **kwargs)

        monkeypatch.setattr(socket, "create_connection", only_fixture)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield port, calls
        finally:
            server.shutdown()
            thread.join(5)


def _capped_sse_task(port, maximum):
    task = config_for(port, "sse")
    task["source"].update(duration_seconds=3, max_messages=3)
    task["source"]["sse_response_stream"] = {"contract": "native-sse-plaintext-v1", "maximum_bytes": maximum}
    task["project"]["root"] = "."
    task["http"]["auto_browser_fallback"] = False
    task["plugins"] = {"paths": [], "enabled_market_plugins": []}
    task["updates"] = {"identity_fields": ["data"], "notifications": {"enabled": False, "include_removed": True}}
    return task


@pytest.mark.parametrize("raw_limit", [0, True, "1024", 2**63, None])
def test_native_sse_response_policy_rejects_nonpositive_or_noninteger_values(tmp_path, raw_limit):
    from omnicrawler.core.config import load_config

    task = tmp_path / "task.json"
    task.write_text(json.dumps(_capped_sse_task(8000, raw_limit)), encoding="utf-8")
    with pytest.raises(ValueError, match=r"sse_response_stream.maximum_bytes"):
        load_config(task)


@pytest.mark.parametrize("sections", [
    {"http": {"proxy": "http://127.0.0.1:7777"}},
    {"http": {"respect_robots": False}},
    {"source": {"kind": "long_poll"}},
    {"source": {"headers": {"X-Local-Fixture": "test"}}},
    {"source": {"seeds": ["https://denied.invalid/feed?q=1"]}},
    {"plugins": {"paths": ["not-loaded"], "enabled_market_plugins": []}},
])
def test_native_sse_response_policy_refuses_unsupported_effective_shape(tmp_path, sections):
    from omnicrawler.core.config import load_config

    task = tmp_path / "task.json"
    config = _capped_sse_task(8000, 1024)
    for section, values in sections.items():
        config[section].update(values)
    task.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match=r"sse_response_stream"):
        load_config(task)
    assert not (tmp_path / "work").exists()


@pytest.mark.parametrize("failure", [
    "cap", "framing", "fixed_short", "chunk_trailer_short", "transfer_and_length",
    "duplicate_length", "duplicate_encoding", "close_delimited", "malformed_header", "redirect", "unfinished",
])
def test_native_sse_response_guard_holds_fresh_failure_and_prior_rolling_output(tmp_path, monkeypatch, failure):
    from omnicrawler.core.errors import NativeSseObservationRejectedError, NativeSseResponseLimitExceededError
    from omnicrawler.services.application_service import ApplicationService

    if failure == "cap":
        complete = b"data: complete-but-unpublished\n\n"
        packet = _fixed_sse(complete + b": unread tail\n")
        maximum = len(packet) - 1
        exception = NativeSseResponseLimitExceededError
    elif failure == "framing":
        packet = _chunked_sse(b"48\r\ndata: interrupted chunk")
        maximum = len(packet) + 512
        exception = NativeSseObservationRejectedError
    elif failure in {
        "fixed_short", "chunk_trailer_short", "transfer_and_length", "duplicate_length", "duplicate_encoding",
        "close_delimited", "malformed_header",
    }:
        complete = b"data: complete-but-unpublished\n\n"
        last_chunk = f"{len(complete):x}\r\n".encode() + complete + b"\r\n0\r\n"
        if failure == "fixed_short":
            packet = _fixed_sse(complete, declared=len(complete) + 32)
        elif failure == "chunk_trailer_short":
            packet = _chunked_sse(last_chunk)
        elif failure == "close_delimited":
            packet = _NATIVE_SSE_HEADER + b"\r\n" + complete
        elif failure == "malformed_header":
            header_end = b"\r\n\r\n"
            packet = _fixed_sse(complete).replace(
                header_end, b"\r\ninvalid header line\r\nTransfer-Encoding: chunked" + header_end, 1,
            )
        else:
            ambiguous = {
                "transfer_and_length": b"Transfer-Encoding: chunked\r\n",
                "duplicate_length": f"Content-Length: {len(complete)}\r\n".encode(),
                "duplicate_encoding": b"Content-Encoding: identity\r\nContent-Encoding: gzip\r\n",
            }[failure]
            packet = _fixed_sse(complete).replace(b"Content-Length:", ambiguous + b"Content-Length:", 1)
            if failure == "transfer_and_length":
                packet = packet.removesuffix(complete) + last_chunk + b"\r\n"
        maximum = len(packet) + 512
        exception = NativeSseObservationRejectedError
    elif failure == "unfinished":
        packet = _fixed_sse(b"data: incomplete\n")
        maximum = len(packet) + 512
        exception = NativeSseObservationRejectedError
    else:
        packet = b"HTTP/1.1 302 Found\r\nLocation: /elsewhere\r\nContent-Length: 0\r\n\r\n"
        maximum = len(packet) + 512
        exception = NativeSseObservationRejectedError

    with _direct_native_feed(monkeypatch, [_fixed_sse(_NATIVE_SSE_COMPLETE), packet]) as (port, calls):
        task_file = tmp_path / "task.json"
        config = _capped_sse_task(port, len(_fixed_sse(_NATIVE_SSE_COMPLETE)))
        task_file.write_text(json.dumps(config), encoding="utf-8")
        result = ApplicationService(task_file).run(resume=False)
        assert result["status"] == "succeeded"
        work = tmp_path / "work"
        assert [row["data"] for row in delivered(work, "sse")] == ["old"]
        names = ("pipeline_summary.json", "records.csv", "records.jsonl")
        paths = [work / "output" / name for name in names]
        prior = [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths]
        assert json.loads(prior[0][0])["run_id"] == result["run_id"]
        assert calls.count("/robots.txt") == 1 and calls.count("/feed") == 1

        config["source"]["sse_response_stream"]["maximum_bytes"] = maximum
        task_file.write_text(json.dumps(config), encoding="utf-8")
        with pytest.raises(exception) as error:
            ApplicationService(task_file).run(resume=False)
        if failure == "cap":
            assert f"{maximum}/{maximum}" in str(error.value)
        else:
            assert type(error.value) is NativeSseObservationRejectedError
            if failure == "fixed_short":
                assert "收齐 Content-Length 前" in str(error.value)
            if failure in {"framing", "chunk_trailer_short", "transfer_and_length", "duplicate_length", "close_delimited"}:
                assert "固定长度响应" in str(error.value)
            if failure == "malformed_header":
                assert "响应头格式不完整" in str(error.value)

        assert calls.count("/feed") == 2 and "/elsewhere" not in calls
        assert [(path.read_bytes(), path.stat().st_mtime_ns) for path in paths] == prior
        with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT run_id,status,summary_json FROM runs ORDER BY rowid").fetchall()
            assert len(rows) == 2 and rows[0][0] == result["run_id"]
            run_id, status, summary_json = rows[1]
            summary = json.loads(summary_json)
            assert status == "failed" and summary["processed"] == 0 and summary["error"]
            assert db.execute("SELECT count(*) FROM records WHERE run_id=?", (run_id,)).fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM export_commits WHERE run_id=?", (run_id,)).fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM semantic_changes WHERE run_id=?", (run_id,)).fetchone() == (0,)


def test_native_sse_response_policy_is_absent_by_default_and_legacy_eof_unchanged(tmp_path, monkeypatch):
    from omnicrawler.core.config import load_config
    from omnicrawler.core.native_sse_policy import native_sse_response_policy
    from omnicrawler.services.application_service import ApplicationService

    with _direct_native_feed(monkeypatch, [_fixed_sse(b"data: legacy unseparated\n")]) as (port, calls):
        task = tmp_path / "task.json"
        config = config_for(port, "sse")
        config["project"]["root"] = "."
        task.write_text(json.dumps(config), encoding="utf-8")
        assert native_sse_response_policy(load_config(task)) is None
        result = ApplicationService(task).run()
        assert result["status"] == "succeeded" and calls.count("/feed") == 1
        assert [row["data"] for row in delivered(tmp_path / "work", "sse")] == ["legacy unseparated"]
