from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnicrawler.runtime.execution_backend import LocalWorkerBackend
from omnicrawler.services.result_working_changes import read_working_preview


def test_native_worker_proves_which_run_owns_live_rows(tmp_path: Path) -> None:
    second, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/second":
                second.set()
                if not release.wait(20):
                    self.send_error(500)
                    return
            body = json.dumps([{"id": 1 if self.path == "/first" else 2}]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        backend = LocalWorkerBackend()
        try:
            port = server.server_port
            root = f"http://127.0.0.1:{port}"
            config = tmp_path / "task.yaml"
            config.write_text(json.dumps({
                "project": {"name": "working", "root": ".", "workspace": "work"},
                "source": {"kind": "rest", "seeds": [root + "/first", root + "/second"]},
                "http": {"allow_private_network": True, "respect_robots": False, "delay_seconds": 0},
                "egress": {"allowed_domains": ["127.0.0.1"], "allowed_ports": [port], "maximum_requests": 4},
                "crawl": {"max_pages": 2, "concurrency": 1},
                "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
                "storage": {"working_records_enabled": True},
                "outputs": {"jsonl": True, "csv": True, "xlsx": False},
            }), encoding="utf-8")
            backend.start(config)
            assert backend.session is not None and backend.session.pid != os.getpid()
            assert second.wait(10)
            active = backend.status()
            run_id = active["working_run_id"]
            assert active["status"] == "running" and "run_id" not in active
            preview = read_working_preview(tmp_path / "work" / "state.sqlite3", run_id)
            assert preview.run_status == "running" and len(preview.rows) == 1
            assert json.loads(preview.rows[0][2]) == {"id": 1}
            release.set()
            deadline = time.monotonic() + 15
            while (final := backend.status())["status"] == "running" and time.monotonic() < deadline:
                time.sleep(0.05)
            assert final["status"] == "succeeded" and final["working_run_id"] == final["run_id"] == run_id
            assert len(read_working_preview(tmp_path / "work" / "state.sqlite3", run_id).rows) == 2
        finally:
            release.set()
            if backend.session is not None:
                with contextlib.suppress(Exception):
                    backend.shutdown()
            server.shutdown()
            thread.join(3)


def test_latest_verified_manifest_remains_visible_after_non_publication(tmp_path: Path) -> None:
    pytest.importorskip("PySide6")
    from omnicrawler.gui.delegates.result_delivery import _manifest

    output = tmp_path / "output"
    output.mkdir()
    csv = output / "records.csv"
    csv.write_text("name\nOld verified\n", encoding="utf-8")
    latest = output / "pipeline_summary.json"
    latest.write_text(json.dumps({
        "status": "cancelled", "run_id": "cancelled",
        "export": {"delivery_outcome": {"status": "not_published", "reason": "cancelled"}},
    }), encoding="utf-8")
    assert _manifest(tmp_path) == ("", {})
    final = output / "summary.json"
    final.write_text(json.dumps({"run_id": "completed", "files": {"csv": str(csv)}}), encoding="utf-8")
    assert _manifest(tmp_path) == ("completed", {"csv": csv})
    latest.write_text('{"run_id":"inconsistent"}', encoding="utf-8")
    assert _manifest(tmp_path) == ("", {})
