"""One producer's confirmed release stays subordinate to its actual caller."""
from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from omnicrawler.core.models import CrawlRequest
from omnicrawler.state import StateStore
from omnicrawler.state.page_commit import PageCommit


@pytest.fixture
def publication(tmp_path):
    with StateStore(tmp_path / "db.sqlite3") as store:
        run = store.start_run("chain", "chain.yaml")
        store.enqueue(CrawlRequest("https://example.org/list"))
        first = store.claim(1, worker=run)[0]
        task = PageCommit(store, run, first)
        detail = CrawlRequest("https://example.org/detail", depth=1, parent_url=first.url)
        assert task.enqueue(detail) and not task.enqueue(detail)
        task.save_discovery_edges(run, first.fingerprint, [
            {"fingerprint": detail.fingerprint, "decision": "enqueued", "url": detail.url},
        ])
        yield store, task, detail


def _assert_private(conn, task):
    rows = conn.execute("SELECT url,status FROM frontier ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [(task.parent.url, "in_progress")]
    assert conn.execute("SELECT COUNT(*) FROM stage_checkpoints").fetchone()[0] == 0


@pytest.mark.parametrize("owner", ["begin", "record_stage"])
def test_page_commit_respects_outer_rollback(publication, owner):
    store, task, detail = publication
    with closing(sqlite3.connect(store.path)) as reader:
        sql = []
        store.conn.set_trace_callback(sql.append)
        with pytest.raises(RuntimeError, match="caller abort"):
            with store.record_stage_transaction() if owner == "record_stage" else store.conn:
                if owner == "begin":
                    store.conn.execute("BEGIN")
                task.confirm(task.parent.url, 200)
                assert store.conn.in_transaction
                assert store.conn.execute("SELECT status FROM frontier WHERE url=?", (detail.url,)).fetchone()[0] == "pending"
                assert store.checkpoint(task.run_id, "fetch", task.parent.fingerprint)["status"] == "succeeded"
                _assert_private(reader, task)
                raise RuntimeError("caller abort")
        assert "COMMIT" not in [s.strip().upper() for s in sql]
        _assert_private(reader, task)
    _assert_private(store.conn, task)
    assert not store.conn.in_transaction


def test_reclaim_cannot_be_acknowledged_by_stale_run(publication):
    store, task, _ = publication
    other = store.start_run("unrelated", "other.yaml")
    store.prepare_cycle()
    assert store.claim(1, worker=other)[0].fingerprint == task.parent.fingerprint
    with pytest.raises(ValueError, match="no longer active"):
        task.confirm(task.parent.url, 200)
    _assert_private(store.conn, task)
    assert not store.conn.in_transaction


def test_publication_never_binds_edges_to_another_run_or_parent(publication):
    store, task, detail = publication
    with pytest.raises(ValueError, match="not bound"):
        task.save_discovery_edges("wrong", task.parent.fingerprint, [])
    with pytest.raises(ValueError, match="not bound"):
        task.save_discovery_edges(task.run_id, detail.fingerprint, [])
    _assert_private(store.conn, task)


def test_committed_child_is_frozen_duplicate_safe_and_claimable_once(publication):
    store, task, detail = publication
    original = detail.url
    detail.url = "https://example.org/changed"
    task.confirm(task.parent.url, 200)
    assert not store.conn.in_transaction
    with pytest.raises(ValueError, match="no longer active"):
        task.confirm(task.parent.url, 200)
    assert [item.url for item in store.claim(10)] == [original]
    assert not store.claim(1)


@pytest.mark.parametrize("reason", ["different_render", "other_parent", "already_queued", "not_declared"])
def test_unrelated_duplicates_never_acquire_this_pages_chain(tmp_path, reason):
    import json

    with StateStore(tmp_path / "claims.sqlite3") as state:
        run = state.start_run("one", "job.yaml")
        root = CrawlRequest("https://example.org/start")
        state.enqueue(root)
        parent = state.claim(1, worker=run)[0]
        page = PageCommit(state, run, parent)
        first = CrawlRequest("https://example.org/next", depth=1, priority=42,
                             parent_url="https://example.org/another" if reason == "other_parent" else parent.url,
                             render=reason == "different_render", meta={"anchor": "original"})
        if reason == "already_queued":
            assert state.enqueue(first)
        else:
            assert page.enqueue(first)
        candidate = CrawlRequest(first.url, depth=1, parent_url=parent.url,
                                 meta={"_api_pagination_generated": True, "_api_pagination_seen": [parent.fingerprint]})
        assert candidate.fingerprint == first.fingerprint
        assert not page.enqueue_source(candidate, parent.url, None if reason == "not_declared" else candidate.fingerprint)
        page.confirm(parent.url, 200)
        row = state.conn.execute("SELECT * FROM frontier WHERE fingerprint=?", (first.fingerprint,)).fetchone()
        assert json.loads(row["meta_json"]) == {"anchor": "original"}
        assert row["priority"] == 42 and row["render"] == first.render and row["parent_url"] == first.parent_url
