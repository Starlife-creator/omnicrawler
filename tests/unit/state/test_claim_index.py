"""Pending head index is disposable and never authoritative for eligibility."""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from omnicrawler.core.models import CrawlRequest
from omnicrawler.state import StateStore
from omnicrawler.state.claim_index import head_query
from omnicrawler.state.state_store_queue import PaginationTurns


def _claim(state, size=1, strategy="priority", *, capacity=1, host_stable=True, **kwargs):
    return state.claim(size, strategy, domain_scope=lambda url: urlsplit(url).hostname or "",
                       domain_capacity=lambda _: capacity, host_stable=host_stable, **kwargs)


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
                         pagination=PaginationTurns(3, since_next=3), host_stable=True)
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

        rows = db.claim(3, "priority", domain_scope=scope, domain_capacity=lambda _: 2, host_stable=True)
        assert len(rows) == 2 and len(calls) < 10
        assert [row.url for row in rows] == ["https://one.example/20", "https://one.example/55"]
        assert not _claim(db, 1, "dfs", capacity=0)
        for dfs, due in [(False, False), (True, False), (False, True)]:
            plan = db.conn.execute("EXPLAIN QUERY PLAN " + head_query(dfs=dfs, due=due))
            details = " ".join(str(r["detail"]) for r in plan)
            assert ("claim_next" if due else "claim_deep" if dfs else "claim_first") in details
            assert "USE TEMP B-TREE" not in details
            assert "SCAN f " not in details


def test_sparse_frontier_looks_at_each_bucket_once_per_batch(tmp_path):
    with StateStore(tmp_path / "db.sqlite3") as db:
        with db.record_stage_transaction():
            for i in range(64):
                db.enqueue(CrawlRequest(f"https://h{i}.example/{i}", priority=i))
        calls = []

        def scope(url):
            calls.append(url)
            return urlsplit(url).hostname or ""

        rows = db.claim(16, "priority", domain_scope=scope, domain_capacity=lambda _: 4, host_stable=True)
        assert [r.url for r in rows] == [f"https://h{i}.example/{i}" for i in range(63, 47, -1)]
        # At most one admission probe per bucket, plus accounting for claimed rows.
        assert len(calls) <= 64 + 16
        assert db.pending_count() == 48


@pytest.mark.parametrize("host_stable", [False, True])
def test_pagination_turn_refreshes_fairness_inside_a_claim(tmp_path, host_stable):
    with StateStore(tmp_path / "db.sqlite3") as db:
        for host, priority, is_next in [("a", 10, False), ("b", 8, True), ("b", 7, False), ("a", 1, False)]:
            db.enqueue(CrawlRequest(f"https://{host}.example/{priority}", depth=1, priority=priority,
                                    meta={"_priority_next": is_next}))
        batch = _claim(db, 3, capacity=2, pagination=PaginationTurns(1), host_stable=host_stable)
        # A, then the due Next on B. A has waited longer than B, so the next
        # round must return to A before B's higher-priority second row.
        assert [r.url for r in batch] == ["https://a.example/10", "https://b.example/8", "https://a.example/1"]


@pytest.mark.parametrize("strategy,expected", [
    ("priority", [9, 8, 7, 6, 5, 4]),
    ("dfs", [2, 3, 4, 5, 6, 7]),
])
@pytest.mark.parametrize("host_stable", [False, True])
def test_batched_claim_merges_alias_heads_and_refills_only_within_quota(
    tmp_path, strategy, expected, host_stable,
):
    with StateStore(tmp_path / "db.sqlite3") as db:
        for priority in range(2, 10):
            host = "other" if priority % 2 == 0 else ("alias" if priority in (7, 3) else "primary")
            db.enqueue(CrawlRequest(f"https://{host}.example/{priority}", depth=11 - priority,
                                    priority=priority, meta={"_priority_route": str(priority % 3)}))

        def scope(url):
            return "other" if urlsplit(url).hostname == "other.example" else "shared"

        rows = db.claim(8, strategy, domain_scope=scope, domain_capacity=lambda _: 3, host_stable=host_stable)
        assert [int(r.url.rsplit("/", 1)[1]) for r in rows] == expected
        assert db.pending_count() == 2


def test_default_claim_does_not_hide_a_different_scope_behind_a_blocked_path(tmp_path):
    with StateStore(tmp_path / "db.sqlite3") as db:
        db.enqueue(CrawlRequest("https://one.example/blocked", priority=10))
        db.enqueue(CrawlRequest("https://one.example/open", priority=1))
        rows = db.claim(2, "priority", domain_scope=lambda url: urlsplit(url).path,
                        domain_capacity=lambda url: int(url.endswith("/open")))
        assert [row.url for row in rows] == ["https://one.example/open"]
        assert db.pending_count() == 1


def test_default_claim_does_not_reuse_head_capacity_for_a_blocked_sibling(tmp_path):
    with StateStore(tmp_path / "db.sqlite3") as db:
        db.enqueue(CrawlRequest("https://one.example/open", priority=10))
        db.enqueue(CrawlRequest("https://one.example/blocked", priority=1))
        rows = db.claim(2, "priority", domain_scope=lambda _: "same",
                        domain_capacity=lambda url: 2 if url.endswith("/open") else 0)
        assert [row.url for row in rows] == ["https://one.example/open"]
        assert db.pending_count() == 1


def test_feedback_uses_exact_score_ties_only_and_never_rewrites_frontier(tmp_path):
    path = tmp_path / "db.sqlite3"
    first = CrawlRequest("https://one.example/a", depth=1, priority=3)
    peer = CrawlRequest("https://one.example/b", depth=2, priority=3)
    higher = CrawlRequest("https://one.example/c", depth=2, priority=3.001)
    # Duplicate nominations cannot turn a tie-breaker into a score.
    def hints():
        return [(peer.fingerprint, peer.url)] * 4

    with StateStore(path) as db:
        for row in (first, peer, higher):
            db.enqueue(row)
        assert not _claim(db, capacity=0, feedback=hints)
        assert not db.rows("SELECT 1 FROM claim_heads h JOIN frontier f ON f.id=h.id "
                           "WHERE h.priority<>f.priority OR h.depth<>f.depth")
        won = _claim(db, size=3, capacity=2, feedback=hints)
        assert [(r.url, r.priority, r.depth) for r in won] == [(higher.url, 3.001, 2), (peer.url, 3, 2)]
        db.mark_done(higher.fingerprint)
        db.prepare_cycle()
        assert _claim(db)[0].url == first.url
    with StateStore(path) as db:
        db.prepare_cycle()
        assert _claim(db)[0].url == first.url
        assert _claim(db)[0].url == peer.url


def test_feedback_rechecks_identity_next_turn_and_error_cleanup(tmp_path):
    first = CrawlRequest("https://one.example/a", depth=1, priority=3)
    peer = CrawlRequest("https://one.example/b", depth=2, priority=3)
    with StateStore(tmp_path / "db.sqlite3") as db:
        db.enqueue(first)
        db.enqueue(peer)
        assert _claim(db, feedback=lambda: [(peer.fingerprint, first.url)])[0].url == first.url
        db.prepare_cycle()
        def capacity(url):
            raise ValueError("capacity probe")
        def hints():
            return [(peer.fingerprint, peer.url)]
        with pytest.raises(ValueError, match="capacity probe"):
            db.claim(1, "priority", domain_scope=lambda _: "one", domain_capacity=capacity,
                     host_stable=True, feedback=hints)
        assert _claim(db)[0].url == first.url
        db.prepare_cycle()
        peer.meta["_priority_next"] = True
        assert not db.enqueue(peer)
        assert _claim(db, feedback=hints)[0].url == first.url
        db.prepare_cycle()
        assert _claim(db, pagination=PaginationTurns(1, since_next=1), feedback=hints)[0].url == peer.url


def test_update_pending_priorities_refreshes_claim_heads_and_rolls_back(tmp_path):
    with StateStore(tmp_path / "commit.sqlite3") as db:
        old = CrawlRequest("https://one.example/a", priority=1)
        peer = CrawlRequest("https://one.example/b", priority=2)
        db.enqueue(old)
        db.enqueue(peer)
        assert _claim(db, 1, capacity=0) == []  # materialize the connection-local heads
        ids = {row["url"]: row["id"] for row in db.rows("SELECT id,url FROM frontier")}
        assert db.update_pending_priorities([(ids[old.url], 5.0)]) == 1
        assert _claim(db, 1)[0].url == old.url
    with StateStore(tmp_path / "rollback.sqlite3") as db:
        old = CrawlRequest("https://one.example/a", priority=1)
        peer = CrawlRequest("https://one.example/b", priority=2)
        db.enqueue(old)
        db.enqueue(peer)
        assert _claim(db, 1, capacity=0) == []
        ids = {row["url"]: row["id"] for row in db.rows("SELECT id,url FROM frontier")}
        with pytest.raises(RuntimeError, match="rollback"):
            with db.record_stage_transaction():
                assert db.update_pending_priorities([(ids[old.url], 5.0)]) == 1
                assert _claim(db, 1)[0].url == old.url
                raise RuntimeError("rollback")
        assert _claim(db, 1)[0].url == peer.url
