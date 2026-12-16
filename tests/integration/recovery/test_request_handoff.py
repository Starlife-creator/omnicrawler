"""A stop while persisting a request differs from one after the server receives it."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


@pytest.mark.parametrize("engine", ["urllib", "httpx_async"])
@pytest.mark.parametrize("sent", [False, True])
def test_stop_at_request_handoff(tmp_path, monkeypatch, sent, engine):
    if engine == "httpx_async":
        pytest.importorskip("httpx")
    task = tmp_path / "task.json"
    work = tmp_path / "work"
    traffic = []
    interrupted = threading.Event()

    def stop_once():
        if not interrupted.is_set():
            assert ApplicationService(task).stop()["stop_requested"]
            interrupted.set()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            traffic.append(self.path)
            if sent and self.path == "/second":
                stop_once()
            body = b"User-agent: *\nAllow: /\n" if self.path == "/robots.txt" else json.dumps({"item": self.path}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json" if self.path != "/robots.txt" else "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    def receipt(run):
        with closing(sqlite3.connect((work / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute(
                "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='egress_budget' "
                "AND idempotency_key='task' AND status='succeeded'", (run["run_id"],)
            ).fetchone()
            assert row
            return json.loads(row[0])["requests"]

    original = StateStore.save_checkpoint

    def checkpoint(self, run_id, stage, key, payload, **kwargs):
        original(self, run_id, stage, key, payload, **kwargs)
        if stage == "egress_budget" and payload["requests"] == 4 and not sent:
            stop_once()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        port = server.server_port
        base = f"http://127.0.0.1:{port}"
        config = {
            "project": {"name": "handoff", "workspace": "work", "task_id": "bounded"},
            "source": {"kind": "rest", "seeds": [base + "/first", base + "/second"]},
            "http": {"engine": engine, "allow_private_network": True, "respect_robots": True,
                     "retries": 0, "delay_seconds": 0, "timeout_seconds": 5},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port], "maximum_requests": 5 + int(sent)},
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
            assert receipt(first) == 2
            output = work / "output"
            # pipeline_summary always describes the latest attempt, not a delivery.
            old = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.iterdir()
                   if p.is_file() and p.name != "pipeline_summary.json"}
            assert output / "records.csv" in old
            with monkeypatch.context() as scoped:
                scoped.setattr(StateStore, "save_checkpoint", checkpoint)
                stopped = ApplicationService(task).run(resume=True)
            assert interrupted.is_set() and stopped["status"] == "cancelled"
            assert traffic == ["/robots.txt", "/first", "/robots.txt"] + (["/second"] if sent else [])
            assert receipt(stopped) == len(traffic)
            assert all((p.read_bytes(), p.stat().st_mtime_ns) == data for p, data in old.items())
            assert json.loads((output / "pipeline_summary.json").read_bytes())["run_id"] == stopped["run_id"]
            last = ApplicationService(task).run(resume=True)
            assert last["status"] == "succeeded"
            assert traffic[-2:] == ["/robots.txt", "/second"]
            assert receipt(last) == len(traffic) == 5 + int(sent)
            rows = [json.loads(s)["data"] for s in (output / "records.jsonl").read_text(encoding="utf-8").splitlines()]
            assert rows == [{"item": "/second"}]
        finally:
            server.shutdown()
            thread.join(5)
