from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline import Pipeline


def _make_config(tmp_path: Path, *, concurrency: int, max_pages: int) -> Any:
    """Build a minimal, network-free config for exercising the crawl loop."""
    config_path = tmp_path / "project.yaml"
    workspace = tmp_path / "work"
    config_path.write_text(
        yaml.safe_dump(
            {
                "project": {"name": "schedule-test", "workspace": str(workspace)},
                "source": {"kind": "incremental", "seeds": ["http://127.0.0.1:1/seed"]},
                "crawl": {
                    "max_pages": max_pages,
                    "max_depth": 0,
                    "same_host": True,
                    "concurrency": concurrency,
                },
                "http": {
                    "user_agent": "ScheduleTest/1.0 (+contact: test@example.org)",
                    "respect_robots": False,
                    "delay_seconds": 0,
                    "allow_private_network": True,
                    "retries": 1,
                },
                "extract": {"mode": "html", "fields": {"title": {"selector": "title"}}},
                "outputs": {"jsonl": False, "csv": False, "xlsx": False},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return load_config(config_path)


def _fake_request(index: int) -> CrawlRequest:
    return CrawlRequest(url=f"http://127.0.0.1:1/page{index}", meta={"index": index})


def _fake_result(request: CrawlRequest) -> FetchResult:
    return FetchResult(
        request,
        request.url,
        200,
        {"content-type": "text/html; charset=utf-8"},
        b"<html><title>ok</title></html>",
        0.0,
    )


def _install_frontier(
    pipeline: Pipeline,
    total: int,
    *,
    fetch: Any = None,
) -> None:
    """Seed ``total`` fake requests and neutralise heavy stages.

    ``_handle_result``/``_stage_exports`` are stubbed so the test observes only
    the scheduling behaviour of the crawl loop, while the real StateStore
    frontier bookkeeping (claim/mark_done/mark_failed) still runs.
    """
    requests = [_fake_request(i) for i in range(total)]
    pipeline.source.seed = lambda: iter(requests)  # type: ignore[method-assign]
    pipeline._handle_result = (  # type: ignore[method-assign]
        lambda run_id, result, maximum_depth, **kw: None
    )
    pipeline._stage_exports = (  # type: ignore[method-assign]
        lambda run_id, status, processed, pdf_summary, callback: {
            "run_id": run_id,
            "status": status,
            "processed": processed,
        }
    )
    if fetch is not None:
        pipeline._fetch_checked = fetch  # type: ignore[method-assign]


def _frontier_by_status(pipeline: Pipeline) -> dict[str, int]:
    rows = pipeline.state.rows(
        "SELECT status, COUNT(*) AS n FROM frontier GROUP BY status", ()
    )
    return {row["status"]: row["n"] for row in rows}


def test_last_request_slot_is_available_while_another_is_in_flight(tmp_path: Path) -> None:
    config = _make_config(tmp_path, concurrency=2, max_pages=8)
    config.raw["crawl"]["max_requests"] = 3
    config.raw["resources"]["adaptive_concurrency"] = False
    last_started = threading.Event()
    overlap = []

    def fetch(run_id, request):
        if request.meta["index"] == 1:
            overlap.append(last_started.wait(3))
        if request.meta["index"] == 2:
            last_started.set()
        return _fake_result(request)

    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=5, fetch=fetch)
        assert pipeline.run()["processed"] == 3
        assert overlap == [True]
        assert _frontier_by_status(pipeline) == {"done": 3, "pending": 2}
        assert pipeline.state.rows("SELECT json_extract(payload_json,'$.submission_budget.submitted') AS n "
                                   "FROM stage_checkpoints WHERE stage='crawl'")[0]["n"] == 3


def test_occupied_domain_then_failed_inflight_does_not_drop_pending(tmp_path: Path) -> None:
    import threading

    config = _make_config(tmp_path, concurrency=2, max_pages=100)
    release = threading.Event()
    calls = []

    def fetch(run_id, request):
        index = request.meta["index"]
        calls.append(index)
        if index == 1:
            assert release.wait(3)
        if index < 2:
            raise ConnectionError("controlled failure")
        return _fake_result(request)

    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=3, fetch=fetch)
        claim = pipeline.state.claim

        def controlled_claim(*args, **kwargs):
            batch = claim(*args, **kwargs)
            if not batch:
                release.set()
            return batch

        pipeline.state.claim = controlled_claim
        try:
            result = pipeline.run()
            assert sorted(calls) == [0, 1, 2]
            assert result["processed"] == 1
            assert _frontier_by_status(pipeline).get("pending", 0) == 0
        finally:
            release.set()


def test_successful_redirect_target_discovered_during_handling_is_not_refetched(
    tmp_path: Path,
) -> None:
    """真实调度链应在下一轮 claim 前把精确重定向目标收敛为 done。"""
    config = _make_config(tmp_path, concurrency=1, max_pages=5)
    original = CrawlRequest("http://example.org/items?page=1")
    redirected = "http://www.example.org/items?page=1"
    calls: list[str] = []

    with Pipeline(config) as pipeline:
        pipeline.source.seed = lambda: iter((original,))  # type: ignore[method-assign]

        def fetch(_run_id: str, request: CrawlRequest) -> FetchResult:
            calls.append(request.url)
            return FetchResult(
                request,
                redirected,
                200,
                {"content-type": "text/html; charset=utf-8"},
                b"<html><title>items</title></html>",
                0.0,
            )

        def handle(_run_id: str, result: FetchResult, _maximum_depth: int, **_kw: Any) -> None:
            # 对应真实 source.discover：从重定向后的 DOM 再次看到当前页。
            pipeline.state.enqueue(result.request.with_url(result.final_url))

        pipeline._fetch_checked = fetch  # type: ignore[method-assign]
        pipeline._handle_result = handle  # type: ignore[method-assign]
        pipeline._stage_exports = (  # type: ignore[method-assign]
            lambda run_id, status, processed, pdf_summary, callback: {
                "run_id": run_id,
                "status": status,
                "processed": processed,
            }
        )

        summary = pipeline.run()
        frontier = {
            row["url"]: row["status"]
            for row in pipeline.state.rows("SELECT url, status FROM frontier")
        }

    assert summary["status"] == "succeeded"
    assert calls == [original.url]
    assert frontier[redirected] == "done"


def test_rolling_window_never_exceeds_concurrency_and_stops_at_limit(
    tmp_path: Path,
) -> None:
    """连续调度: 在途窗口不超上限, 且达到 limit 精确停止 (无超额 claim)。"""
    concurrency = 4
    limit = 8
    config = _make_config(tmp_path, concurrency=concurrency, max_pages=limit)

    active = 0
    max_active = 0
    calls = 0
    lock = threading.Lock()

    def fetch(run_id: str, request: CrawlRequest) -> FetchResult:
        nonlocal active, max_active, calls
        with lock:
            active += 1
            calls += 1
            max_active = max(max_active, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return _fake_result(request)

    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=20, fetch=fetch)
        summary = pipeline.run()

        assert summary["status"] == "succeeded"
        # Exact limit stop: never fetch more than the cap even with 20 available.
        assert calls == limit
        # Rolling window utilisation: multiple requests overlap in flight ...
        assert max_active >= 2
        # ... but the window never exceeds the concurrency ceiling.
        assert max_active <= concurrency
        by_status = _frontier_by_status(pipeline)
        assert by_status.get("done", 0) == limit
        assert by_status.get("in_progress", 0) == 0


def test_frontier_exhaustion_exits_before_limit(tmp_path: Path) -> None:
    """frontier 提前耗尽: 少于 limit 的种子应在耗尽后正常退出。"""
    config = _make_config(tmp_path, concurrency=4, max_pages=100)
    calls = 0
    lock = threading.Lock()

    def fetch(run_id: str, request: CrawlRequest) -> FetchResult:
        nonlocal calls
        with lock:
            calls += 1
        return _fake_result(request)

    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=5, fetch=fetch)
        summary = pipeline.run()

        assert summary["status"] == "succeeded"
        assert calls == 5
        by_status = _frontier_by_status(pipeline)
        assert by_status.get("done", 0) == 5
        assert by_status.get("in_progress", 0) == 0
        assert by_status.get("pending", 0) == 0


def test_per_url_failure_isolated_under_concurrency(tmp_path: Path) -> None:
    """逐 URL 失败隔离: 部分 URL 失败不影响其余在途请求处理。"""
    config = _make_config(tmp_path, concurrency=3, max_pages=100)

    def fetch(run_id: str, request: CrawlRequest) -> FetchResult:
        if request.meta.get("index", -1) % 3 == 0:
            raise ConnectionError("simulated failure")
        return _fake_result(request)

    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=9, fetch=fetch)
        summary = pipeline.run()

        # 2026-09-11 终态语义：有页面交付、但同时存在错误记录 → partial_success
        # （即 completed_with_errors）。逐 URL 失败的**隔离**语义未变，
        # 变的只是终态标签——不再把它含混地报成 succeeded。
        assert summary["status"] == "partial_success"
        by_status = _frontier_by_status(pipeline)
        # indices 0,3,6 fail (retries=1 -> permanent failed); the other 6 succeed.
        assert by_status.get("failed", 0) == 3
        assert by_status.get("done", 0) == 6
        assert by_status.get("in_progress", 0) == 0
        errors = pipeline.state.rows(
            "SELECT error_type FROM errors WHERE run_id=?", (summary["run_id"],)
        )
        assert any(e["error_type"] == "ConnectionError" for e in errors)


def test_should_stop_drains_inflight_without_orphans(tmp_path: Path) -> None:
    """停止路径: should_stop 触发后排空在途请求, 不留 in_progress 孤儿。"""
    concurrency = 4
    config = _make_config(tmp_path, concurrency=concurrency, max_pages=100)
    started = 0
    lock = threading.Lock()

    def fetch(run_id: str, request: CrawlRequest) -> FetchResult:
        nonlocal started
        with lock:
            started += 1
        time.sleep(0.02)
        return _fake_result(request)

    def should_stop() -> bool:
        with lock:
            return started >= 1

    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=20, fetch=fetch)
        summary = pipeline.run(should_stop=should_stop)

        assert summary["status"] == "cancelled"
        assert pipeline.egress._task_disabled.is_set()
        by_status = _frontier_by_status(pipeline)
        # The window submitted in the first iteration is drained cleanly.
        assert by_status.get("in_progress", 0) == 0
        assert by_status.get("done", 0) <= concurrency
        # Remaining seeds stay pending for a later resume.
        assert by_status.get("pending", 0) >= 20 - concurrency


def test_pause_stop_signal_drains_inflight(tmp_path: Path) -> None:
    """暂停/停止信号: wait_if_paused 返回 False 时排空在途并标记取消。"""
    concurrency = 3
    config = _make_config(tmp_path, concurrency=concurrency, max_pages=100)
    calls = {"n": 0}

    def fetch(run_id: str, request: CrawlRequest) -> FetchResult:
        time.sleep(0.01)
        return _fake_result(request)

    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=20, fetch=fetch)

        def wait_if_paused(*, notify: Any = None, poll_seconds: float = 0.25) -> bool:
            calls["n"] += 1
            # Allow the first scheduling iteration, then signal a stop.
            return calls["n"] < 2

        pipeline.run_control.wait_if_paused = wait_if_paused  # type: ignore[method-assign]
        summary = pipeline.run()

        assert summary["status"] == "cancelled"
        assert pipeline.egress._task_disabled.is_set()
        by_status = _frontier_by_status(pipeline)
        assert by_status.get("in_progress", 0) == 0
        assert by_status.get("done", 0) <= concurrency


def test_max_requests_hard_caps_total_dispatch_on_failures(tmp_path: Path) -> None:
    """S1.2.4：大面积失败时总请求量由 max_requests 封顶，max_pages 仍为成功页语义。"""
    config_path = tmp_path / "project.yaml"
    workspace = tmp_path / "work"
    config_path.write_text(
        yaml.safe_dump(
            {
                "project": {"name": "cap-test", "workspace": str(workspace)},
                "source": {"kind": "incremental", "seeds": ["http://127.0.0.1:1/seed"]},
                "crawl": {
                    "max_pages": 10,
                    "max_requests": 6,
                    "max_depth": 0,
                    "same_host": True,
                    "concurrency": 4,
                },
                "http": {
                    "user_agent": "CapTest/1.0 (+contact: test@example.org)",
                    "respect_robots": False,
                    "delay_seconds": 0,
                    "allow_private_network": True,
                    "retries": 0,
                },
                "extract": {"mode": "html", "fields": {"title": {"selector": "title"}}},
                "outputs": {"jsonl": False, "csv": False, "xlsx": False},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    calls = {"n": 0}
    lock = threading.Lock()

    def fetch(run_id: str, request: CrawlRequest) -> FetchResult:
        with lock:
            calls["n"] += 1
        raise PermissionError("403 simulated")  # 全部失败：不消耗成功页上限

    with Pipeline(config) as pipeline:
        requests = [_fake_request(i) for i in range(20)]
        pipeline.source.seed = lambda: iter(requests)  # type: ignore[method-assign]
        pipeline._handle_result = lambda run_id, result, maximum_depth, **kw: None  # type: ignore[method-assign]
        pipeline._stage_exports = (  # type: ignore[method-assign]
            lambda run_id, status, processed, pdf_summary, callback: {
                "run_id": run_id,
                "status": status,
                "processed": processed,
            }
        )
        pipeline._fetch_checked = fetch  # type: ignore[method-assign]
        summary = pipeline.run()

        assert calls["n"] == 6  # 总请求被 max_requests=6 封顶，而不是 max_pages=10
        crawl = pipeline.state.checkpoint(summary["run_id"], "crawl", "crawl")["payload"]
        assert crawl["submission_budget"] == {"submitted": 6, "maximum": 6, "by_role": {"seed": 6}, "interrupted": False}
        from omnicrawler.pipeline.exporters import export_all

        report = export_all(config, pipeline.state, summary["run_id"])
        assert report["delivery"]["frontier_pending"] == 14
        assert report["delivery"]["submission_budget"]["truncated"] is True
        assert report["delivery"]["page_budget_exhausted"] is False
        # 2026-09-11 终态语义：本例 6 次请求全部失败，一页都没交付 → failed
        # （此前会报 succeeded，属「异常伪装成功」）。
        assert summary["status"] == "failed"
        by_status = _frontier_by_status(pipeline)
        assert by_status.get("in_progress", 0) == 0


def test_negative_max_requests_rejected(tmp_path: Path) -> None:
    """S1.2.4：max_requests < 1 显式报错。"""
    config_path = tmp_path / "project.yaml"
    workspace = tmp_path / "work"
    config_path.write_text(
        yaml.safe_dump(
            {
                "project": {"name": "cap-test", "workspace": str(workspace)},
                "source": {"kind": "incremental", "seeds": ["http://127.0.0.1:1/seed"]},
                "crawl": {
                    "max_pages": 10,
                    "max_requests": 0,
                    "max_depth": 0,
                    "same_host": True,
                    "concurrency": 1,
                },
                "http": {
                    "user_agent": "CapTest/1.0 (+contact: test@example.org)",
                    "respect_robots": False,
                    "delay_seconds": 0,
                    "allow_private_network": True,
                    "retries": 0,
                },
                "extract": {"mode": "html", "fields": {"title": {"selector": "title"}}},
                "outputs": {"jsonl": False, "csv": False, "xlsx": False},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    config = load_config(config_path)
    with Pipeline(config) as pipeline:
        requests = [_fake_request(i) for i in range(3)]
        pipeline.source.seed = lambda: iter(requests)  # type: ignore[method-assign]
        import pytest as _pytest

        with _pytest.raises(ValueError, match="max_requests"):
            pipeline.run()


def test_cancel_at_last_submission_does_not_claim_a_budget_stop(tmp_path: Path) -> None:
    from omnicrawler.pipeline.exporters import export_all

    config = _make_config(tmp_path, concurrency=1, max_pages=5)
    config.raw["crawl"]["max_requests"] = 1
    started = threading.Event()

    def fetch(run_id: str, request: CrawlRequest) -> FetchResult:
        started.set()
        return _fake_result(request)

    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=3, fetch=fetch)
        result = pipeline.run(should_stop=started.is_set)
        assert result["status"] == "cancelled" and pipeline.state.pending_count() == 2
        report = export_all(config, pipeline.state, result["run_id"])
        budget = report["delivery"]["submission_budget"]
        assert budget["submitted"] == budget["maximum"] == 1
        assert budget["interrupted"] and not budget["truncated"]
        assert not report["delivery"]["budget_exhausted"]
        assert "crawl.max_requests" not in " ".join(report["warnings"])


def test_submission_retry_is_counted_separately_without_phantom_truncation(tmp_path: Path) -> None:
    from omnicrawler.pipeline.exporters import export_all

    config = _make_config(tmp_path, concurrency=1, max_pages=5)
    config.raw["crawl"]["max_requests"] = 2
    config.raw["http"]["retries"] = 2
    calls = []

    def fetch(run_id: str, request: CrawlRequest) -> FetchResult:
        calls.append(request.fingerprint)
        if len(calls) == 1:
            raise TimeoutError("first try")
        return _fake_result(request)

    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=1, fetch=fetch)
        result = pipeline.run()
        assert len(calls) == 2 and calls[0] == calls[1]
        assert result["processed"] == 1 and result["status"] == "partial_success"
        assert pipeline.state.rows("SELECT attempts FROM frontier")[0]["attempts"] == 1
        delivery = export_all(config, pipeline.state, result["run_id"])["delivery"]
        assert delivery["frontier_pending"] == 0 and not delivery["budget_exhausted"]
        assert delivery["submission_budget"] == {"maximum": 2, "submitted": 2, "by_role": {"seed": 2},
                                                  "interrupted": False, "truncated": False}


def test_submission_roles_are_bounded_and_late_next_only_counts_once(tmp_path: Path) -> None:
    config = _make_config(tmp_path, concurrency=1, max_pages=6)
    config.raw["crawl"]["max_requests"] = 5
    prefix = "http://127.0.0.1:1/"
    ordinary = CrawlRequest(prefix + "page", depth=1)
    marked = CrawlRequest(prefix + "page", depth=1, meta={"_priority_next": True})
    asset = CrawlRequest(prefix + "asset", depth=1, kind="asset", meta={"_priority_next": True})
    other = CrawlRequest(prefix + "opaque", depth=1, kind="no-unbounded-label")
    with Pipeline(config) as pipeline:
        _install_frontier(pipeline, total=0, fetch=lambda run_id, request: _fake_result(request))
        pipeline.source.seed = lambda: iter([ordinary, marked, asset, other])  # type: ignore[method-assign]
        result = pipeline.run()
        saved = pipeline.state.checkpoint(result["run_id"], "crawl", "crawl")["payload"]["submission_budget"]
        assert saved["by_role"] == {"pagination": 1, "asset": 1, "other": 1}
        assert saved["submitted"] == result["processed"] == 3
