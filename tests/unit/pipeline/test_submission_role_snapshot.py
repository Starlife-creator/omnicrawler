from collections import Counter
from concurrent.futures import Future

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline import Pipeline, _run


@pytest.mark.parametrize("accepted", [True, False])
def test_submission_role_uses_owned_dispatch_snapshot(tmp_path, monkeypatch, accepted):
    config_path = tmp_path / "project.yaml"
    config_path.write_text(yaml.safe_dump({
        "project": {"name": "owned-role", "workspace": str(tmp_path / "work")},
        "source": {"kind": "incremental", "seeds": ["https://owned.invalid/entry"]},
        "crawl": {"max_pages": 2, "max_requests": 2, "max_depth": 1, "concurrency": 1},
        "egress": {"enabled": False},
        "http": {"proxy": "", "delay_seconds": 0},
        "resources": {"adaptive_concurrency": False},
        "extract": {"mode": "html", "fields": {"title": {"selector": "title"}}},
        "outputs": {"jsonl": False, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    counts = Counter()
    dispatched = []
    monkeypatch.setattr(_run, "Counter", lambda: counts)

    class OwnedExecutor:
        def submit(self, fetch, run_id, request):
            # Model a worker modifying only an ordinary diagnostic annotation before submit returns.
            dispatched.append(request.meta.pop("_priority_next"))
            if not accepted:
                raise RuntimeError("owned executor refused dispatch")
            future = Future()
            future.set_result(FetchResult(request, request.url, 200, {}, b"", 0.0))
            return future

    request = CrawlRequest("https://owned.invalid/entry", depth=1, meta={"_priority_next": True})
    with Pipeline(load_config(config_path)) as pipeline:
        def no_fetch(*args, **kwargs):
            pytest.fail("the fake executor must not invoke the production fetcher")

        monkeypatch.setattr(pipeline.source, "seed", lambda: iter([request]))
        monkeypatch.setattr(pipeline, "_get_executor", lambda _: OwnedExecutor())
        monkeypatch.setattr(pipeline, "_fetch_checked", no_fetch)
        monkeypatch.setattr(pipeline, "_handle_result", lambda *args, **kwargs: None)
        monkeypatch.setattr(pipeline, "_stage_exports", lambda run_id, *args: {"run_id": run_id})
        if accepted:
            result = pipeline.run()
            saved = pipeline.state.checkpoint(result["run_id"], "crawl", "crawl")["payload"]
            assert saved["processed"] == 1
            assert saved["submission_budget"] == {
                "maximum": 2, "submitted": 1, "by_role": {"pagination": 1}, "interrupted": False,
            }
            assert counts == {"pagination": 1}
        else:
            with pytest.raises(RuntimeError, match="owned executor refused dispatch"):
                pipeline.run()
            row, = pipeline.state.rows("SELECT run_id, status FROM runs")
            assert row["status"] == "failed"
            assert not pipeline.state.checkpoint(row["run_id"], "crawl", "crawl")
            assert not counts
    assert dispatched == [True]
