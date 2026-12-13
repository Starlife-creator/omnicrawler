"""One claim transaction, including fairness counters and all pagination windows."""
from __future__ import annotations

import sqlite3
from contextlib import closing, nullcontext

import pytest

from omnicrawler.core.models import CrawlRequest
from omnicrawler.state import StateStore
from omnicrawler.state.state_store_queue import PaginationTurns


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("nested", [True, False])
def test_late_stale_turn_rolls_back_the_whole_claim(tmp_path, indexed, nested):
    with StateStore(tmp_path / "db") as state:
        stale = CrawlRequest("https://old.test/next", render=True, depth=1, meta={"_priority_next": True})
        fresh = CrawlRequest("https://new.test/detail", render=True, depth=1, priority=9)
        state.prepare_cycle(browser_selection="a" * 64)
        state.enqueue(stale)
        state.prepare_cycle(browser_selection="b" * 64)
        state.enqueue(fresh)
        state._claim_domain_recent = {"previous": 15}
        turns = PaginationTurns(after=2, since_next=1)
        opts = {"domain_scope": lambda url: url, "domain_capacity": lambda _: 2,
                "host_stable": indexed, "pagination": turns, "worker": "synthetic"}

        def snapshot():
            return list(state.conn.execute("SELECT * FROM frontier ORDER BY id"))

        # The first window admits a valid detail. Only the second window sees the stale Next.
        with state.record_stage_transaction() if nested else nullcontext():
            state.enqueue(CrawlRequest("https://new.test/other", depth=1, priority=3))
            before = snapshot()
            with pytest.raises(ValueError, match="select_option"):
                state.claim(2, "priority", **opts)
            assert snapshot() == before
            assert state._claim_domain_recent == {"previous": 15}
            assert turns.since_next == 1
        assert snapshot() == before and state.pending_count() == 3
        # The index and both counters must remain usable, not just the persisted statuses.
        assert [r.url for r in state.claim(1, "priority", **opts)] == [fresh.url]
        assert turns.since_next == 2 and state._claim_domain_recent[fresh.url] == 16
        assert not state.enqueue(stale, force=True)
        assert [r.url for r in state.claim(1, "priority", **opts)] == [stale.url]
        assert turns.since_next == 0 and state._claim_domain_recent[stale.url] == 17


def test_nonindexed_selection_is_stable_between_read_and_claim(tmp_path):
    path = tmp_path / "db"
    with StateStore(path) as state, closing(sqlite3.connect(path, timeout=0)) as writer:
        state.prepare_cycle(browser_selection="a" * 64)
        state.enqueue(CrawlRequest("https://one.test", render=True))
        locks: list[int | None] = []

        def scope(url):
            if not locks:
                try:
                    writer.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    locks.append(exc.sqlite_errorcode)
                else:
                    writer.rollback()
                    locks.append(None)
            return url

        batch = state.claim(1, "random", domain_scope=scope, domain_capacity=lambda _: 1, host_stable=True)
        assert [r.url for r in batch] == ["https://one.test"]
        assert locks == [sqlite3.SQLITE_BUSY]


def test_rejected_claim_does_not_own_an_existing_caller_transaction(tmp_path):
    with StateStore(tmp_path / "db") as state:
        state.prepare_cycle(browser_selection="a" * 64)
        state.enqueue(CrawlRequest("https://one.test", render=True))
        state.prepare_cycle(browser_selection="b" * 64)
        state.conn.execute("BEGIN IMMEDIATE")
        state.conn.execute("UPDATE frontier SET priority=91")
        with pytest.raises(ValueError, match="select_option"):
            state.claim(1)
        assert state.conn.in_transaction
        assert tuple(state.conn.execute("SELECT priority,status FROM frontier").fetchone()) == (91, "pending")
        state.conn.rollback()
        assert tuple(state.conn.execute("SELECT priority,status FROM frontier").fetchone()) == (0, "pending")


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("begin", ["BEGIN", "BEGIN IMMEDIATE"])
def test_bad_second_winner_preserves_caller_write_and_commit_authority(tmp_path, indexed, begin):
    path = tmp_path / "db"
    with StateStore(path) as state, closing(sqlite3.connect(path)) as observer:
        state.prepare_cycle(browser_selection="a" * 64)
        state.enqueue(CrawlRequest("https://old.test/next", render=True, depth=1, meta={"_priority_next": True}))
        state.prepare_cycle(browser_selection="b" * 64)
        fresh = CrawlRequest("https://new.test/detail", render=True, depth=1)
        state.enqueue(fresh)
        state._claim_domain_recent = {"prior": 9}
        turns = PaginationTurns(after=2, since_next=1)
        query = "SELECT priority,status,attempts,worker,claimed_at FROM frontier ORDER BY id"
        original = observer.execute(query).fetchall()
        state.conn.execute(begin)
        state.conn.execute("UPDATE frontier SET priority=7 WHERE fingerprint=?", (fresh.fingerprint,))
        changed = [tuple(row) for row in state.conn.execute(query)]
        assert changed != original
        with pytest.raises(ValueError, match="select_option"):
            state.claim(2, "priority", domain_scope=lambda url: url, domain_capacity=lambda _: 2,
                        host_stable=indexed, pagination=turns, worker="test")
        assert state.conn.in_transaction and observer.execute(query).fetchall() == original
        assert [tuple(row) for row in state.conn.execute(query)] == changed
        assert turns.since_next == 1 and state._claim_domain_recent == {"prior": 9}
        state.conn.commit()
        assert observer.execute(query).fetchall() == changed


@pytest.mark.parametrize("indexed", [True, False])
def test_only_the_caller_may_commit_a_successful_nested_claim(tmp_path, indexed):
    path = tmp_path / "db"
    with StateStore(path) as state, closing(sqlite3.connect(path)) as observer:
        state.prepare_cycle(browser_selection="a" * 64)
        row = CrawlRequest("https://one.test", render=True)
        state.enqueue(row)
        state.conn.execute("BEGIN")
        opts = {"domain_scope": lambda url: url, "domain_capacity": lambda _: 1, "host_stable": indexed}
        assert [r.url for r in state.claim(1, **opts)] == [row.url]
        assert state.conn.in_transaction
        assert state.conn.execute("SELECT status FROM frontier").fetchone()[0] == "in_progress"
        assert observer.execute("SELECT status FROM frontier").fetchone()[0] == "pending"
        state.conn.rollback()
        assert [r.url for r in state.claim(1, **opts)] == [row.url]
        assert observer.execute("SELECT status FROM frontier").fetchone()[0] == "in_progress"
