"""An immediate stop must survive the pipeline's run-control reset."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from omnicrawler.services.application_service import ApplicationService


def test_stop_before_pipeline_reset_still_cancels_the_run(tmp_path: Path) -> None:
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            requests.append(self.path)
            raw = (b"User-agent: *\nAllow: /\n" if self.path == "/robots.txt"
                   else b'<html><body><article class="card"><span class="value">31</span></article></body></html>')
            mime = "text/plain" if self.path == "/robots.txt" else "text/html"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            path = tmp_path / "task.json"
            path.write_text(json.dumps({
                "project": {"name": "immediate stop", "workspace": "work"},
                "source": {"kind": "crawl", "seeds": [base + "/item"]},
                "http": {"allow_private_network": True, "timeout_seconds": 10, "delay_seconds": 0},
                "crawl": {"max_pages": 1, "max_depth": 0, "concurrency": 1},
                "extract": {"mode": "html", "item_selector": "article.card",
                            "fields": {"value": {"selector": ".value", "required": True}}},
                "outputs": {"jsonl": True, "csv": True, "xlsx": False},
                "ai": {"mode": "disabled"},
            }), encoding="utf-8")
            workspace = tmp_path / "work"
            workspace.mkdir()
            service = ApplicationService(path)
            service.stop()  # arrives before Pipeline.run() resets run_control.json
            result = service.run()
            assert result["status"] == "cancelled", result
            assert not result.get("records")
            assert "/item" not in requests, requests
            assert not list((workspace / "output").glob("records.*"))
        finally:
            server.shutdown()
            thread.join(timeout=5)
