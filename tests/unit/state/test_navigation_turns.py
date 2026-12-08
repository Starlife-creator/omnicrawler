"""Turns reorder only eligible frontier rows; no budget, scope, status or identity changes."""
from urllib.parse import urlsplit

from omnicrawler.core.models import CrawlRequest
from omnicrawler.state.state_store import StateStore
from omnicrawler.state.state_store_queue import PaginationTurns


def add(store, url, priority=0, **meta):
    return store.enqueue(CrawlRequest("https://" + url, priority=priority, depth=1, meta=meta))


def test_mixed_batch_and_next_duplicate_at_kept_fingerprint(tmp_path):
    with StateStore(tmp_path / "queue.db") as db:
        for n in range(5):
            assert add(db, f"x.test/detail/{n}", 1)
        assert add(db, "x.test/p/2")
        assert not add(db, "x.test/p/2", _priority_next=True)
        assert add(db, "x.test/p/3", _api_pagination_generated=True)
        turns = PaginationTurns(after=2)
        batch = db.claim(7, "priority", pagination=turns)
        assert [urlsplit(r.url).path for r in batch] == ["/detail/0", "/detail/1", "/p/2", "/detail/2",
                                                       "/detail/3", "/p/3", "/detail/4"]
        done = batch[2]
        db.mark_done(done.fingerprint)
        assert not add(db, "x.test/p/2", _priority_next=True)
        assert db.pending_count() == 0


def test_unavailable_next_domain_does_not_idle_or_override_domain_limits(tmp_path):
    with StateStore(tmp_path / "queue.db") as db:
        for n in range(4):
            assert add(db, f"open.test/detail/{n}", 1)
        assert add(db, "busy.test/n", _priority_next=True)
        turns = PaginationTurns(after=1, since_next=1)
        opts = {"domain_scope": lambda url: urlsplit(url).netloc, "pagination": turns}
        first = db.claim(4, "priority", domain_capacity=lambda url: int("open.test" in url), **opts)
        assert [r.url for r in first] == ["https://open.test/detail/0"]
        second = db.claim(3, "priority", domain_capacity=lambda url: 1, **opts)
        assert [r.url for r in second] == ["https://busy.test/n", "https://open.test/detail/1"]


def test_due_next_slot_favors_oldest_eligible_next_even_if_new_one_has_higher_score(tmp_path):
    with StateStore(tmp_path / "queue.db") as db:
        add(db, "x.test/older", _priority_next=True)
        add(db, "x.test/newer", 7, _priority_next=True)
        request, = db.claim(1, "priority", pagination=PaginationTurns(after=2, since_next=2))
        assert request.url.endswith("/older")
