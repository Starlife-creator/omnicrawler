"""Real loopback collectors, separate ApplicationService lifetimes, no collector doubles."""
from __future__ import annotations

import csv
import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from omnicrawler.services.application_service import ApplicationService


@contextmanager
def local_feed(kind, connections, empty_second=False):
    if kind == "websocket":
        serve = pytest.importorskip("websockets.sync.server").serve

        def send(socket):
            connections.append("message")
            socket.send(json.dumps({"item": len(connections)}))
            socket.send(json.dumps({"item": "spare"}))
            socket.close()

        with serve(send, "127.0.0.1", 0) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield "ws", server.socket.getsockname()[1]
            finally:
                server.shutdown()
                thread.join(5)
        return

    class Feed(BaseHTTPRequestHandler):
        def do_GET(self):
            connections.append(self.path)
            body = json.dumps({"item": len(connections)}).encode()
            mime = "application/json"
            if kind == "sse":
                mime = "text/event-stream"
                body = b"data: " + body + b"\n\ndata: spare\n\n"
                if empty_second and len(connections) == 2:
                    body = b""
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Feed) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield "http", server.server_port
        finally:
            server.shutdown()
            thread.join(5)


@pytest.mark.parametrize(("kind", "edge"), [
    ("sse", ""), ("long_poll", ""), ("websocket", ""), ("sse", "empty"), ("websocket", "overflow"),
])
def test_resume_spends_remaining_events_once(kind, edge, tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    task = tmp_path / "task.json"
    calls: list[str] = []
    with local_feed(kind, calls, empty_second=edge == "empty") as (scheme, port):
        task.write_text(json.dumps({
            "project": {"name": "bounded", "task_id": "feed", "workspace": "work"},
            "source": {"kind": kind, "seeds": [f"{scheme}://127.0.0.1:{port}/feed"],
                       "max_messages": 2, "duration_seconds": 30},
            "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port],
                       "maximum_requests": 5, "maximum_bytes": 1024},
            "http": {"engine": "urllib", "respect_robots": False, "allow_private_network": True,
                     "delay_seconds": 0, "timeout_seconds": 3, "retries": 0},
            "crawl": {"max_pages": 10, "concurrency": 1},
            "extract": {"mode": "json", "item_path": "$"},
            "outputs": {"csv": True, "jsonl": True, "xlsx": False},
        }), encoding="utf-8")
        output = tmp_path / "work/output"
        for index in (1, 2):
            if index == 2 and edge:
                saved = {p: p.read_bytes() for p in output.iterdir() if p.is_file()}
                if edge == "empty":
                    empty = ApplicationService(task).run(resume=True)
                    assert empty["processed"] == 0
                    assert empty["export"]["delivery_outcome"]["status"] == "not_published"
                else:
                    changed = json.loads(task.read_text(encoding="utf-8"))
                    changed["egress"]["maximum_bytes"] = 12
                    task.write_text(json.dumps(changed), encoding="utf-8")
                    with pytest.raises(PermissionError):
                        ApplicationService(task).run(resume=True)
                assert len(calls) == 2
                assert all(p.read_bytes() == data for p, data in saved.items())
                if edge == "overflow":
                    return
            run = ApplicationService(task).run(resume=index == 2, max_pages=1 if index == 1 else 5)
            assert run["processed"] == 1
            assert len(calls) == index + int(index == 2 and edge == "empty")
            with (output / "records.csv").open(encoding="utf-8-sig", newline="") as f:
                row, = csv.DictReader(f)
            record = json.loads((output / "records.jsonl").read_text(encoding="utf-8"))
            assert row["record_id"] == record["record_id"] and run["run_id"] == record["run_id"]
            if index == 1:
                original = task.read_text(encoding="utf-8")
                changed = json.loads(original)
                changed["source"]["seeds"] = [f"{scheme}://127.0.0.1:{port}/changed"]
                task.write_text(json.dumps(changed), encoding="utf-8")
                with pytest.raises(ValueError, match="来源"):
                    ApplicationService(task).run(resume=True)
                changed = json.loads(original)
                changed["egress"]["maximum_requests"] = 1
                task.write_text(json.dumps(changed), encoding="utf-8")
                with pytest.raises(PermissionError, match="网络额度"):
                    ApplicationService(task).run(resume=True)
                task.write_text(original, encoding="utf-8")
                assert len(calls) == 1
        assert run["stream_budget"]["cumulative_events"] == 2
        old = {p: p.read_bytes() for p in output.iterdir() if p.is_file()}
        with pytest.raises(ValueError, match="事件预算"):
            ApplicationService(task).run(resume=True)
        assert len(calls) == 2 + int(edge == "empty")
        assert all(p.read_bytes() == data for p, data in old.items())
