"""Opt-in overlap between finished fetch result processing and the next fetches."""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        server = cast(Any, self.server)
        server.hits.append(self.path)
        time.sleep(server.delay)
        index = int(self.path.rsplit("/", 1)[-1])
        body = json.dumps({"items": [{"id": index, "value": f"v{index}"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):  # noqa: N802
        return


@pytest.fixture
def local_api():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.hits = []  # type: ignore[attr-defined]
    server.delay = 0.01  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _config(path: Path, server, overlap: bool) -> Path:
    raw = {
        "project": {"name": "overlap", "workspace": str(path.parent / path.stem)},
        "source": {"kind": "crawl", "seeds": [f"http://127.0.0.1:{server.server_port}/item/{i}" for i in range(8)]},
        "crawl": {"max_pages": 8, "max_depth": 0, "same_host": True, "allow_domains": ["127.0.0.1"],
                  "concurrency": 2, "overlap_processing": overlap, "drain_timeout_seconds": 3},
        "http": {"user_agent": "OverlapTest/1.0 (+contact: test@example.org)", "allow_private_network": True,
                 "respect_robots": False, "delay_seconds": 0, "retries": 0, "timeout_seconds": 5},
        "extract": {"mode": "json", "item_path": "$.items[*]",
                    "fields": {"id": {"path": "id"}, "value": {"path": "value"}}},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return path


def test_overlap_processing_matches_serial_and_notifies_once(tmp_path, local_api, monkeypatch):
    original = Pipeline._handle_result
    active = 0
    lock = threading.Lock()
    def slow(self, *args, **kwargs):
        nonlocal active
        with lock:
            active += 1
        try:
            time.sleep(0.005)
            return original(self, *args, **kwargs)
        finally:
            with lock:
                active -= 1
    monkeypatch.setattr(Pipeline, "_handle_result", slow)
    outputs = {}
    peaks = {}
    for overlap in (False, True):
        local_api.hits.clear()
        config = load_config(_config(tmp_path / f"{overlap}.yaml", local_api, overlap))
        progress: list[Any] = []
        with Pipeline(config) as pipeline:
            summary = pipeline.run(callback=lambda event, details, progress=progress: progress.append(details.get("processed")) if event == "crawl_progress" else None)
        assert summary["status"] == "succeeded" and summary["processed"] == 8
        peaks[overlap] = pipeline._overlap_ready_peak
        assert progress == list(range(1, 9))
        assert len(local_api.hits) == len(set(local_api.hits)) == 8
        lines = (config.workspace / "output" / "records.jsonl").read_text(encoding="utf-8").splitlines()
        outputs[overlap] = sorted((row["source_url"], json.dumps(row["data"], sort_keys=True)) for row in map(json.loads, lines))
    assert outputs[True] == outputs[False] and len(outputs[True]) == 8
    assert peaks[True] <= 4 and peaks[False] == 0


def test_overlap_processing_cancels_and_drains_ready_results(tmp_path, local_api):
    config = load_config(_config(tmp_path / "cancel.yaml", local_api, True))
    progress: list[Any] = []
    with Pipeline(config) as pipeline:
        summary = pipeline.run(
            callback=lambda event, details, progress=progress: progress.append(details.get("processed")) if event == "crawl_progress" else None,
            should_stop=lambda: len(progress) >= 3,
        )
        peak = pipeline._overlap_ready_peak
    assert summary["status"] == "cancelled"
    assert progress == list(range(1, len(progress) + 1)) and 3 <= len(progress) <= 8
    assert summary["processed"] == len(progress)
    assert peak <= 4
    assert (config.workspace / "output" / "pipeline_summary.json").is_file()

