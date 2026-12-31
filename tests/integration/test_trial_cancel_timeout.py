"""Real loopback trials stop cleanly and report timeout separately from success."""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from omnicrawler.core.config import load_config
from omnicrawler.pipeline_ops.preflight import run_sample


@contextmanager
def _server(*, stop: threading.Event | None = None, slow: bool = False):
    requested: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            requested.append(self.path)
            if self.path == "/robots.txt":
                raw, mime = b"User-agent: *\nAllow: /\n", "text/plain"
            elif slow and self.path == "/slow":
                time.sleep(2.5)
                raw, mime = b"<html><body><article class=\"card\"><span class=\"item\">OWNED-1</span></article></body></html>", "text/html"
            else:
                if stop is not None and self.path == "/a":
                    stop.set()
                raw, mime = b"<html><body><article class=\"card\"><span class=\"item\">OWNED-1</span></article></body></html>", "text/html"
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
            yield f"http://127.0.0.1:{server.server_port}", requested
        finally:
            server.shutdown()
            thread.join(timeout=4)


def _task(tmp_path: Path, base: str, *, runtime: int = 0) -> Path:
    path = tmp_path / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "trial stop", "workspace": "work"},
        "source": {"kind": "crawl", "seeds": [f"{base}/a", f"{base}/b", f"{base}/c"]},
        "http": {"allow_private_network": True, "timeout_seconds": 10, "delay_seconds": 0},
        "resources": {"maximum_runtime_seconds": runtime},
        "crawl": {"max_pages": 3, "max_depth": 0, "concurrency": 1},
        "extract": {"mode": "html", "item_selector": "article.card",
                    "fields": {"item": {"selector": ".item", "required": True}}},
        "outputs": {"jsonl": False, "csv": False, "xlsx": False},
        "ai": {"mode": "disabled"},
    }), encoding="utf-8")
    return path


def test_trial_stop_is_cancelled_and_never_accepted(tmp_path: Path) -> None:
    stop = threading.Event()
    with _server(stop=stop) as (base, requested):
        result = run_sample(load_config(_task(tmp_path, base)), pages=3, should_stop=stop.is_set)
    sample = result["sample"]
    assert result["ok"] is False
    assert sample["decision"] == "cancelled" and sample["status"] == "cancelled"
    assert sample["accepted"] is False and sample["processed"] < 3
    proof = json.loads(Path(result["acceptance_reference"]).read_text(encoding="utf-8"))
    assert proof["decision"] == "cancelled"
    assert "/a" in requested


def test_trial_runtime_limit_is_timed_out_not_an_ordinary_failure(tmp_path: Path) -> None:
    with _server(slow=True) as (base, _requested):
        task = tmp_path / "slow.json"
        task.write_text(json.dumps({
            "project": {"name": "trial timeout", "workspace": "work"},
            "source": {"kind": "crawl", "seeds": [f"{base}/slow"]},
            "http": {"allow_private_network": True, "timeout_seconds": 10, "delay_seconds": 0},
            "resources": {"maximum_runtime_seconds": 1},
            "crawl": {"max_pages": 3, "max_depth": 0, "concurrency": 1},
            "extract": {"mode": "html", "item_selector": "article.card",
                        "fields": {"item": {"selector": ".item", "required": True}}},
            "outputs": {"jsonl": False, "csv": False, "xlsx": False},
            "ai": {"mode": "disabled"},
        }), encoding="utf-8")
        result = run_sample(load_config(task), pages=3)
    sample = result["sample"]
    assert result["ok"] is False
    assert sample["decision"] == "timed_out" and sample["status"] == "timed_out"
    assert sample["accepted"] is False
    proof = json.loads(Path(result["acceptance_reference"]).read_text(encoding="utf-8"))
    assert proof["decision"] == "timed_out"
