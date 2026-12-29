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
        if getattr(server, "padding", 0):
            body += b" " * server.padding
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
    server.padding = 0  # type: ignore[attr-defined]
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


def test_export_projects_before_last_progress_and_reuses_lines(tmp_path, local_api, monkeypatch):
    from omnicrawler.pipeline import exporters
    from omnicrawler.pipeline.live_export import LiveExport

    path = _config(tmp_path / "live.yaml", local_api, True)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["crawl"]["overlap_export"] = True
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    config = load_config(path)
    projected = threading.Event()
    workers = []
    original = LiveExport._write

    def observe(*args, **kwargs):
        workers.append(threading.current_thread())
        original(*args, **kwargs)
        projected.set()

    def progress(event, details):
        if event == "crawl_progress" and details["processed"] == 2:
            assert projected.wait(2)
            assert not (config.workspace / "output" / "records.jsonl").exists()

    monkeypatch.setattr(LiveExport, "_write", observe)
    with Pipeline(config) as pipeline:
        summary = pipeline.run(callback=progress)
        with pipeline.state.delivery_record_rows(summary["run_id"]) as rows:
            expected = [row["record_id"] for row in rows]
        output = config.workspace / "output" / "records.jsonl"
        prepared = output.read_bytes()
        exporters.export_all(config, pipeline.state, summary["run_id"])
        assert output.read_bytes() == prepared
        assert pipeline._overlap_export_stats["reused"] == 8
    assert summary["status"] == "succeeded"
    assert len(workers) == 8 and all(not worker.is_alive() for worker in workers)
    lines = (config.workspace / "output" / "records.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["record_id"] for line in lines] == expected


@pytest.mark.parametrize("mode", ["cancel", "disk", "oversized", "saturated"])
def test_live_export_preserves_previous_and_bounds_spill(tmp_path, local_api, monkeypatch, mode):
    from omnicrawler.pipeline.live_export import LiveExport

    path = _config(tmp_path / "limits.yaml", local_api, True)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["crawl"].update(overlap_export=True, overlap_ready_bytes=1 if mode == "oversized" else 2048)
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    config = load_config(path)
    output = config.workspace / "output" / "records.jsonl"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(b"previous")
    original = LiveExport._write
    started = threading.Event()

    def write(self, payload):
        started.set()
        if mode == "disk":
            raise OSError(28, "no space")
        if mode == "cancel":
            time.sleep(0.15)
        if mode == "saturated":
            self.max_pages = 1
        original(self, payload)

    monkeypatch.setattr(LiveExport, "_write", write)
    with Pipeline(config) as pipeline:
        if mode == "disk":
            with pytest.raises(RuntimeError, match="JSONL"):
                pipeline.run()
        elif mode == "cancel":
            assert pipeline.run(should_stop=started.is_set)["status"] == "cancelled"
        else:
            assert pipeline.run()["status"] == "succeeded"
            assert len(output.read_bytes().splitlines()) == 8
            stats = pipeline._overlap_export_stats
            assert stats["reused"] == 0
            assert stats["oversized"] == 8 if mode == "oversized" else stats["saturated"]
        assert pipeline._overlap_export_stats["peak_bytes"] <= raw["crawl"]["overlap_ready_bytes"]
    if mode in ("cancel", "disk"):
        assert output.read_bytes() == b"previous"
    assert not any(thread.name == "jsonl-export" for thread in threading.enumerate())


def test_live_export_waits_for_bytes_and_wakes_on_consumer_error(monkeypatch):
    from omnicrawler.pipeline.live_export import LiveExport
    from omnicrawler.quality.delivery_privacy import DeliveryPrivacy

    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    errors = []

    def fail(self, payload):
        entered.set()
        assert release.wait(3)
        raise OSError("disk failed")

    monkeypatch.setattr(LiveExport, "_write", fail)
    live = LiveExport(DeliveryPrivacy(), 4, lambda: False, lambda: None)

    def producer():
        try:
            live.enqueue(b"x")
        except RuntimeError as exc:
            errors.append(exc.__cause__)
        finally:
            done.set()

    thread = threading.Thread(target=producer)
    try:
        live.enqueue(b"1234")
        assert entered.wait(2)
        thread.start()
        assert not done.wait(0.1)
        assert live.peak == 4
        release.set()
        assert done.wait(2)
        assert len(errors) == 1 and isinstance(errors[0], OSError)
    finally:
        release.set()
        live.close()
        if thread.ident:
            thread.join(2)
    assert not live.worker.is_alive() and not thread.is_alive()


def test_backpressure_and_live_export_wait_stats_are_bounded(tmp_path, local_api, monkeypatch):
    from omnicrawler.pipeline.live_export import LiveExport

    local_api.padding = 15000
    path = _config(tmp_path / "pressure.yaml", local_api, True)
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["crawl"].update(overlap_export=True, overlap_ready_bytes=5000)
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    config = load_config(path)
    original = LiveExport._write

    def slow_write(self, payload):
        time.sleep(0.2)
        original(self, payload)

    monkeypatch.setattr(LiveExport, "_write", slow_write)
    with Pipeline(config) as pipeline:
        summary = pipeline.run()
        stats = pipeline._overlap_export_stats
        events = pipeline._overlap_backpressure_events
        seconds = pipeline._overlap_backpressure_seconds
        ready_bytes = pipeline._overlap_ready_bytes_peak
    assert summary["status"] == "succeeded" and summary["processed"] == 8
    assert events >= 1 and seconds > 0
    assert ready_bytes > 0 and ready_bytes <= 5000 + 2 * 2 * (15000 + 200)
    assert stats["wait_events"] >= 1 and stats["wait_seconds"] > 0
    assert stats["spill_peak_bytes"] > 0
    assert stats["peak_bytes"] <= 5000
    assert len((config.workspace / "output" / "records.jsonl").read_text(encoding="utf-8").splitlines()) == 8
    assert not any(thread.name == "jsonl-export" for thread in threading.enumerate())


def test_overlap_follows_a_link_only_discovered_by_the_last_page(tmp_path):
    class _LateHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            server = cast(Any, self.server)
            server.hits.append(self.path)
            time.sleep(server.delay)
            if self.path == "/entry":
                cards = "".join(
                    f'<article class="item"><span class="id">{i}</span>'
                    f'<h2 class="title">item {i}</h2><a href="/item/{i}">detail</a></article>'
                    for i in range(4)
                )
                body = f"<html><body>{cards}</body></html>"
            elif self.path.startswith("/item/"):
                index = int(self.path.rsplit("/", 1)[-1])
                tail = '<a href="/tail">tail</a>' if index == 3 else ""
                body = (
                    f'<html><body><article class="item"><span class="id">{index}</span>'
                    f'<h2 class="title">item {index}</h2></article>{tail}</body></html>'
                )
            elif self.path == "/tail":
                body = '<html><body><article class="item"><span class="id">99</span>'
                body += '<h2 class="title">tail 99</h2></article></body></html>'
            else:
                self.send_response(404)
                self.end_headers()
                return
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):  # noqa: N802
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _LateHandler)
    server.hits = []  # type: ignore[attr-defined]
    server.delay = 0.01  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    results = {}
    try:
        for overlap, concurrency in ((False, 1), (True, 2)):
            cast(Any, server).hits.clear()
            name = f"late-{overlap}"
            path = tmp_path / f"{name}.yaml"
            raw = {
                "project": {"name": name, "workspace": str(tmp_path / name)},
                "source": {"kind": "crawl", "seeds": [f"http://127.0.0.1:{server.server_port}/entry"]},
                "crawl": {
                    "max_pages": 6, "max_depth": 2, "same_host": True,
                    "allow_domains": ["127.0.0.1"], "concurrency": concurrency,
                    "overlap_processing": overlap, "overlap_export": overlap,
                    "drain_timeout_seconds": 3,
                },
                "http": {
                    "user_agent": "LateLinkTest/1.0 (+contact: test@example.org)",
                    "allow_private_network": True, "respect_robots": False,
                    "delay_seconds": 0, "retries": 0, "timeout_seconds": 5,
                },
                "extract": {
                    "mode": "html", "item_selector": "article.item",
                    "fields": {
                        "id": {"selector": ".id", "type": "text"},
                        "title": {"selector": ".title", "type": "text"},
                    },
                },
                "outputs": {"jsonl": True, "csv": False, "xlsx": False},
            }
            path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            config = load_config(path)
            progress: list[Any] = []
            published_early: list[bool] = []
            def progress_cb(event, details, config=config, progress=progress, published_early=published_early):
                if event == "crawl_progress":
                    progress.append(details["processed"])
                    if details["processed"] < 6 and (config.workspace / "output" / "summary.json").exists():
                        published_early.append(True)
            with Pipeline(config) as pipeline:
                summary = pipeline.run(callback=progress_cb)
                reused = (pipeline._overlap_export_stats.get("reused", 0) if overlap else 0)
                ready_peak = pipeline._overlap_ready_peak
            records = [json.loads(line) for line in (config.workspace / "output" / "records.jsonl").read_text(encoding="utf-8").splitlines()]
            results[overlap] = {
                "summary": summary, "progress": progress, "hits": list(cast(Any, server).hits),
                "data": sorted(json.dumps(row["data"], sort_keys=True) for row in records),
                "published_early": published_early, "reused": reused, "ready_peak": ready_peak,
            }
    finally:
        server.shutdown()
        server.server_close()

    for result in results.values():
        assert result["summary"]["status"] == "succeeded" and result["summary"]["processed"] == 6
        assert result["progress"] == list(range(1, 7)) and not result["published_early"]
        assert len(result["hits"]) == len(set(result["hits"])) == 6
    assert results[True]["data"] == results[False]["data"]
    assert any('"id": "99"' in item for item in results[True]["data"])
    # Entry page yields 4 records, four detail pages 4, and the discovered tail 1.
    assert results[True]["reused"] == 9 and results[True]["ready_peak"] > 0


@pytest.mark.parametrize("limit", [1, 1048576])
def test_large_page_polls_stop_even_when_queue_never_blocks(tmp_path, monkeypatch, limit):
    from omnicrawler.pipeline import live_export
    from omnicrawler.quality.delivery_privacy import DeliveryPrivacy
    from omnicrawler.state import StateStore

    stop = threading.Event()
    original = live_export._pack
    scanned = 0

    def pack(row):
        nonlocal scanned
        scanned += 1
        if scanned == 8:
            stop.set()
            time.sleep(0.075)
        return original(row)

    monkeypatch.setattr(live_export, "_pack", pack)
    monkeypatch.setattr(live_export.LiveExport, "_write", lambda self, payload: None)
    with StateStore(tmp_path / "large.sqlite3") as state:
        run = state.start_run("large", "input")
        with state.conn:
            state.conn.executemany(
                "INSERT INTO records VALUES(?,?,?,?,?,?,?,?)",
                ((str(i), run, "fp", "https://example.invalid", "item", "{}", "{}", "now")
                 for i in range(3000)),
            )
        live = live_export.LiveExport(DeliveryPrivacy(), limit, stop.is_set, lambda: None)
        try:
            live.submit(state, run)
            assert live.cancelled and scanned <= 9
        finally:
            live.close()
        assert not live.worker.is_alive()
