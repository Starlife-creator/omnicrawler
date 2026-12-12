"""Pending head index is disposable and never authoritative for eligibility."""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from omnicrawler.core.models import CrawlRequest
from omnicrawler.state import StateStore
from omnicrawler.state.claim_index import head_query
from omnicrawler.state.state_store_queue import PaginationTurns


def _claim(state, size=1, strategy="priority", *, capacity=1, **kwargs):
    return state.claim(size, strategy, domain_scope=lambda url: urlsplit(url).netloc,
                       domain_capacity=lambda _: capacity, **kwargs)


def test_index_tracks_external_writes_rollback_resets_and_reopen(tmp_path):
    path = tmp_path / "db.sqlite3"
    first = CrawlRequest("https://one.example/a")
    second = CrawlRequest("https://one.example/b", priority=10)
    with StateStore(path) as a, StateStore(path) as b:
        assert _claim(a) == []
        a.enqueue(first)
        with pytest.raises(RuntimeError):
            with a.record_stage_transaction():
                a.enqueue(second)
                assert _claim(a)[0].url == second.url
                raise RuntimeError("rollback")
        assert _claim(a)[0].url == first.url
        b.enqueue(second)
        assert _claim(a)[0].url == second.url
        b.prepare_cycle()
        assert _claim(b)[0].url == second.url
        assert _claim(a)[0].url == first.url
        assert _claim(a) == _claim(b) == []
        a.mark_done(second.fingerprint)
        a.mark_done(first.fingerprint)
        assert not b.enqueue(first, force=True)
        assert _claim(a)[0].url == first.url
        a.mark_failed(first, RuntimeError("transient"), 2)
        assert _claim(a)[0].url == first.url
        assert not a.rows("SELECT 1 FROM main.sqlite_master WHERE name LIKE 'claim_%'")
    with StateStore(path) as reopened:
        reopened.prepare_cycle()
        assert _claim(reopened)[0].url == first.url
        assert _claim(reopened) == []


def test_indexed_turns_recheck_aliases_capacity_and_next_annotations(tmp_path):
    with StateStore(tmp_path / "db.sqlite3") as db:
        rows = [CrawlRequest("https://" + host + ".example/" + str(i), depth=i, priority=10 - i)
                for i, host in enumerate(("a", "b", "c", "b", "a", "c"))]
        for row in rows:
            db.enqueue(row)
        assert _claim(db, capacity=0) == []
        rows[3].meta["_priority_next"] = True
        assert not db.enqueue(rows[3])
        def scope(url):
            return "shared" if urlsplit(url).hostname in {"a.example", "b.example"} else "other"

        batch = db.claim(6, "priority", domain_scope=scope, domain_capacity=lambda _: 1,
                         pagination=PaginationTurns(3, since_next=3))
        assert [row.url for row in batch] == [rows[3].url, rows[2].url]
        assert [row.url for row in _claim(db, 4, "dfs", capacity=1)] == [
            rows[5].url, rows[4].url, rows[1].url,
        ]
        assert db.pending_count() == 1


def test_only_bucket_heads_resolve_domains_and_sorted_lookups_use_indexes(tmp_path):
    with StateStore(tmp_path / "db.sqlite3") as db:
        with db.record_stage_transaction():
            for i in range(1000):
                db.enqueue(CrawlRequest(f"https://one.example/{i}", depth=i % 5, priority=i % 7))
        calls = []

        def scope(url):
            calls.append(url)
            return "one"

        rows = db.claim(3, "priority", domain_scope=scope, domain_capacity=lambda _: 2)
        assert len(rows) == 2 and len(calls) < 10
        assert [row.url for row in rows] == ["https://one.example/20", "https://one.example/55"]
        assert not _claim(db, 1, "dfs", capacity=0)
        for dfs, due in [(False, False), (True, False), (False, True)]:
            plan = db.conn.execute("EXPLAIN QUERY PLAN " + head_query(dfs=dfs, due=due))
            details = " ".join(str(r["detail"]) for r in plan)
            assert ("claim_next" if due else "claim_deep" if dfs else "claim_first") in details
            assert "USE TEMP B-TREE" not in details
            assert "SCAN f " not in details
