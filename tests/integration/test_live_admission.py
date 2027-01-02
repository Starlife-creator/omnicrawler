import time
from types import SimpleNamespace

import pytest

from omnicrawler.runtime.user_priority import PrioritySignals
from omnicrawler.services.quality_benchmark import TASKS, run_task


@pytest.mark.parametrize("engine", ["urllib", "httpx_async"])
def test_real_pipeline_uses_response_feedback_without_changing_delivery(tmp_path, monkeypatch, engine):
    from omnicrawler.fetching import async_fetcher, http_client
    from omnicrawler.pipeline import _run
    from omnicrawler.runtime.live_concurrency import LiveConcurrency
    from omnicrawler.services import quality_benchmark

    # Python 3.12 on Windows can complete fast requests inside one monotonic tick.
    # Freeze only the fetcher's coarse clock; retain the real short-duration clock.
    clock = SimpleNamespace(monotonic=lambda: 100.0, perf_counter=time.perf_counter, sleep=time.sleep)
    monkeypatch.setattr(http_client if engine == "urllib" else async_fetcher, "time", clock)
    task_config = quality_benchmark._task_config

    def configure(*args, **kwargs):
        config = task_config(*args, **kwargs)
        config["http"]["engine"] = engine
        return config

    monkeypatch.setattr(quality_benchmark, "_task_config", configure)
    observed = []
    original = LiveConcurrency.observe
    def observe(self, latency, **signals):
        observed.append(latency)
        return original(self, latency, **signals)
    monkeypatch.setattr(LiveConcurrency, "observe", observe)
    monkeypatch.setattr(_run, "local_resource_pressure", lambda _limit: False)
    from omnicrawler.runtime.user_priority import PrioritySignals
    monkeypatch.setattr(_run, "local_user_priority_signals",
                        lambda **_kwargs: PrioritySignals(False, 10, 20))
    score = run_task(TASKS[0], workdir=tmp_path / "actual")
    assert observed and any(value > 0 for value in observed)
    assert score.ok


def test_loopback_pressure_keeps_claims_bounded_without_changing_delivery(tmp_path, monkeypatch):
    import json
    import sqlite3
    import threading
    from contextlib import closing

    from omnicrawler.pipeline import _run
    from omnicrawler.security.policy import HostRateLimiter
    from omnicrawler.services import quality_benchmark as bench

    paths = tuple(f"/item-{i}" for i in range(12))
    task = bench.BenchmarkTask(
        name="pressure", source_kind="static_html",
        pages=tuple((p, f'<div class="row"><h1>{p}</h1></div>') for p in paths),
        fields=(("title", "h1"),), item_selector="div.row",
        expected=tuple({"title": p} for p in paths), expected_source_paths=paths,
    )
    original = bench._task_config
    original_get = bench._Site.do_GET
    original_wait = HostRateLimiter.wait
    lock = threading.Lock()
    delay = 0.01
    active = 0
    peak = 0
    requests: list[str] = []
    waits: list[float] = []

    def configure(*args, **kwargs):
        config = original(*args, **kwargs)
        config["source"]["seeds"] = [kwargs["base_url"] + p[1:] for p in paths]
        config["crawl"].update(concurrency=2, per_domain_concurrency=2)
        config["http"].update(engine="urllib", delay_seconds=delay)
        return config

    def measured_get(handler):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(active, peak)
            requests.append(handler.path)
        try:
            time.sleep(0.02)
            return original_get(handler)
        finally:
            with lock:
                active -= 1

    def measured_wait(limiter, url):
        waits.append(limiter.delay)
        return original_wait(limiter, url)

    monkeypatch.setattr(bench, "_task_config", configure)
    monkeypatch.setattr(bench._Site, "do_GET", measured_get)
    monkeypatch.setattr(HostRateLimiter, "wait", measured_wait)
    for name, signal, limit in (("normal", False, 2), ("pressure", True, 1), ("unknown", None, 2)):
        active = 0
        peak = 0
        requests.clear()
        waits.clear()
        monkeypatch.setattr(_run, "local_resource_pressure", lambda _limit, value=signal: value)
        monkeypatch.setattr(_run, "local_user_priority_signals",
                            lambda **_kwargs: PrioritySignals(False, 10, 20))
        root = tmp_path / name
        score = run_task(task, workdir=root)
        assert score.ok and score.matched_records == len(paths)
        assert sorted(requests) == sorted(paths) and 0 < peak <= limit
        assert waits == [delay] * len(paths)
        db = root / "work" / "state.sqlite3"
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            row, = conn.execute(
                "SELECT payload_json FROM stage_checkpoints WHERE stage='adaptive' AND idempotency_key='admission'"
            )
            adaptive = json.loads(row[0])
            assert adaptive["maximum"] == 2 and adaptive["final"] == limit
            assert adaptive["machine_pressure"]["latest"] == name
            assert adaptive["user_priority"]["mode"] == "auto"
            assert adaptive["user_priority"]["limit"] <= 2
            assert adaptive["outcomes"]["aware"] is True
            assert sum(item["records"] for item in adaptive["outcomes"]["buckets"].values()) > 0
            assert not any(item["after"] > item["before"] for item in adaptive["adjustments"])
            scheduling = adaptive["scheduling"]
            assert scheduling["samples"] >= 2
            assert scheduling["max_pending_tasks"] >= 1
            assert scheduling["max_pending_bytes"] > 0
            assert scheduling["pending_metadata_bytes"] >= 0
            assert scheduling["max_pending_bytes"] >= scheduling["pending_bytes"]
            assert scheduling["max_task_seconds"] > 0
            assert scheduling["max_no_progress_seconds"] >= 0
            assert "backpressure_events" in scheduling and "overlap_ready_bytes_peak" in scheduling
