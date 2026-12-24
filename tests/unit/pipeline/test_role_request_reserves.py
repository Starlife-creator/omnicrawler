from __future__ import annotations

from concurrent.futures import Future
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline import Pipeline
from omnicrawler.pipeline.submission_budget import allowed_submission_roles, validate_role_reserves


def test_role_reserve_policy_borrows_only_unneeded_capacity():
    reserves = validate_role_reserves({"seed": 1, "page": 2}, 4)
    # page used its own reserve; seed still needs one and there is one free slot left.
    assert "page" in allowed_submission_roles(reserves, {"page": 2}, {"seed": 1, "page": 5}, 4)
    # No free capacity beyond seed's outstanding need: page may not borrow it.
    full = allowed_submission_roles(reserves, {"page": 3}, {"seed": 1, "page": 1}, 4)
    assert "page" not in full and "seed" in full
    # seed has an empty bucket: its reserved slot is banked and page may borrow it.
    released = allowed_submission_roles(reserves, {"page": 2}, {"page": 3}, 4)
    assert "page" in released and "asset" in released


@pytest.mark.parametrize("bad", [{"unknown": 1}, {"page": -1}, {"page": True}, {"page": 4}, {"page": 1, "seed": 4}])
def test_role_reserve_config_rejects_invalid_shapes(bad):
    with pytest.raises(ValueError):
        validate_role_reserves(bad, 3)


def test_pages_borrow_spare_slot_but_pagination_reserve_is_protected(tmp_path: Path):
    config_path = tmp_path / "project.yaml"
    config_path.write_text(yaml.safe_dump({
        "project": {"name": "reserve-test", "workspace": str(tmp_path / "work")},
        "source": {"kind": "incremental", "seeds": ["https://owned.invalid/entry"]},
        "crawl": {"max_pages": 10, "max_requests": 3, "max_depth": 1, "concurrency": 1,
                  "role_request_reserves": {"page": 1, "pagination": 1}},
        "egress": {"enabled": False},
        "http": {"proxy": "", "delay_seconds": 0},
        "resources": {"adaptive_concurrency": False},
        "extract": {"mode": "html", "fields": {"title": {"selector": "title"}}},
        "outputs": {"jsonl": False, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    pages = [CrawlRequest(f"https://owned.invalid/p{i}", depth=1) for i in range(3)]
    nexts = [CrawlRequest(f"https://owned.invalid/n{i}", depth=1, meta={"_priority_next": True}) for i in range(3)]
    requests = [*pages, *nexts]
    submitted: list[CrawlRequest] = []

    class FakeExecutor:
        def submit(self, fetch, run_id, request):
            submitted.append(request)
            future: Future[FetchResult] = Future()
            future.set_result(FetchResult(request, request.url, 200, {}, b"", 0.0))
            return future

    with Pipeline(load_config(config_path)) as pipeline:
        pipeline.source.seed = lambda: iter(requests)  # type: ignore[method-assign]
        pipeline._get_executor = lambda _: FakeExecutor()  # type: ignore[method-assign]
        pipeline._fetch_checked = lambda *a, **k: pytest.fail("fake executor only")  # type: ignore[method-assign]
        pipeline._handle_result = lambda *a, **k: None  # type: ignore[method-assign]
        pipeline._stage_exports = lambda run_id, *a, **k: {"run_id": run_id}  # type: ignore[method-assign]
        result = pipeline.run()
        budget = pipeline.state.checkpoint(result["run_id"], "crawl", "crawl")["payload"]["submission_budget"]
    assert budget["submitted"] == 3 and budget["maximum"] == 3
    assert budget["by_role"] == {"page": 2, "pagination": 1}, [r.url for r in submitted]
    assert [r.url.rsplit("/", 1)[-1][0] for r in submitted] == ["p", "p", "n"]
