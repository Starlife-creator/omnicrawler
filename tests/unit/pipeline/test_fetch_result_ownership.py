"""The coordinator must release acknowledged results without reordering a wait snapshot."""
from __future__ import annotations

import json
import weakref
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, Future, wait
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import FetchResult
from omnicrawler.pipeline import Pipeline, _run


@pytest.mark.parametrize("stop", [False, True], ids=["refill", "drain"])
def test_ack_releases_its_future_before_siblings_refill_and_export(tmp_path, monkeypatch, stop):
    names = [f"item{i}.json" for i in range(6)]
    for name in names:
        (tmp_path / name).write_text(json.dumps([{"title": name}]), encoding="utf8")
    path = tmp_path / "task.yaml"
    path.write_text(json.dumps({
        "project": {"name": "ownership", "root": ".", "workspace": "ws"},
        "source": {"kind": "file", "local_files": names},
        "crawl": {"concurrency": 3, "max_pages": len(names)},
        "resources": {"profile": "performance", "adaptive_concurrency": False},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"title": {"path": "title"}}},
        "outputs": {"jsonl": True, "xlsx": False},
    }), encoding="utf8")

    refs: dict[str, weakref.ReferenceType[Future[FetchResult]]] = {}
    held: list[tuple[Future[FetchResult], FetchResult]] = []
    acks: list[str] = []
    snapshots: list[list[str]] = []
    modes: list[str] = []
    retained: list[tuple[str, str]] = []

    def observe(where):
        retained.extend((where, key) for key in acks if refs[key]() is not None)

    class InlineExecutor:
        # Acyclic futures, no worker thread retaining its last item, and no sleeps or GC races.
        def submit(self, fetch, run_id, request):
            observe("refill")
            future: Future[FetchResult] = Future()
            result = fetch(run_id, request)
            if stop and refs:
                held.append((future, result))
            else:
                future.set_result(result)
            refs[request.url] = weakref.ref(future)
            return future

    def observed_wait(inflight, **kwargs):
        done, pending = wait(inflight, **kwargs)
        modes.append(kwargs.get("return_when", ALL_COMPLETED))
        snapshots.append([future.result().final_url for future in done])
        return done, pending

    def should_stop():
        if not stop or not acks:
            return False
        # Only the first response was ready for FIRST_COMPLETED. Finish its two
        # admitted siblings for the ordinary cancellation drain, with no new claims.
        while held:
            future, result = held.pop()
            future.set_result(result)
        return True

    def callback(event, details):
        if event == "crawl_progress":
            observe("sibling")
            acks.append(details["url"])
        elif event == "crawl":
            observe("before_export")

    with Pipeline(load_config(path)) as pipe:
        monkeypatch.setattr(pipe, "_get_executor", lambda _: InlineExecutor())
        monkeypatch.setattr(_run, "wait", observed_wait)
        summary = pipe.run(run_pdf=False, callback=callback, should_stop=should_stop)
        assert pipe.state.pending_count() == (3 if stop else 0)
        assert not pipe.state.rows("SELECT 1 FROM frontier WHERE status='in_progress'")
        stored = pipe.state.rows("SELECT data_json FROM records WHERE run_id=?", (summary["run_id"],))
        if stop:
            assert not pipe.state.rows("SELECT 1 FROM export_commits WHERE run_id=?", (summary["run_id"],))

    expected = names[:3] if stop else names
    assert summary["status"] == ("cancelled" if stop else "succeeded")
    assert summary["processed"] == summary["records"] == len(expected)
    assert modes == [FIRST_COMPLETED, ALL_COMPLETED if stop else FIRST_COMPLETED]
    assert [len(group) for group in snapshots] == ([1, 2] if stop else [3, 3])
    assert acks == [url for group in snapshots for url in group]
    assert [Path(urlsplit(url).path).name for url in refs] == expected
    assert sorted(json.loads(row["data_json"])["title"] for row in stored) == expected
    if stop:
        assert summary["export"]["delivery_outcome"] == {"status": "not_published", "reason": "cancelled"}
        assert not (tmp_path / "ws" / "output" / "records.jsonl").exists()
    else:
        lines = Path(summary["export"]["files"]["jsonl"]).read_text(encoding="utf-8-sig").splitlines()
        assert sorted(json.loads(row)["data"]["title"] for row in lines) == expected
    assert not retained
