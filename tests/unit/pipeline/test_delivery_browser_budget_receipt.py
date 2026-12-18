"""Keep a proven browser budget block distinct from ordinary delivery limits."""
from pathlib import Path

from omnicrawler.core.config import AppConfig
from omnicrawler.pipeline.exporters import _delivery_page_bounds
from omnicrawler.state import StateStore


def test_browser_budget_reason_only_uses_its_own_succeeded_crawl_checkpoint() -> None:
    config = AppConfig(Path("owned.yaml"), Path("."), {"crawl": {"max_pages": 9}}, Path("."))
    payload = {"frontier": {"pending": 0}, "effective_max_pages": 9, "page_limit_reached": False}

    with StateStore(Path(":memory:")) as state:
        run = state.start_run("owned", str(config.path))
        other = state.start_run("owned", str(config.path))
        state.save_checkpoint(other, "crawl", "crawl", {**payload, "browser_egress_budget_blocked": True})

        for status, extra, expected in (
            ("succeeded", {"browser_egress_budget_blocked": True}, True),
            ("succeeded", {"browser_egress_budget_blocked": 1}, False),
            ("succeeded", {"browser_egress_budget_blocked": False}, False),
            ("succeeded", {}, False),
            ("failed", {"browser_egress_budget_blocked": True}, False),
            ("running", {"browser_egress_budget_blocked": True}, False),
        ):
            state.save_checkpoint(run, "crawl", "crawl", {**payload, **extra}, status=status)
            observed = _delivery_page_bounds(config, state, run, pages_visited=1)
            assert observed.browser_egress_budget_blocked is expected
            assert (observed.pending, observed.page_cut, observed.max_pages, observed.exhausted) == (0, False, 9, False)

        state.finish_run(run, "partial_success", {
            "export": {"delivery": {"browser_egress_budget_blocked": True}},
        })
        assert not _delivery_page_bounds(config, state, run, pages_visited=1).browser_egress_budget_blocked
        assert _delivery_page_bounds(config, state, other, pages_visited=1).browser_egress_budget_blocked
        unknown = _delivery_page_bounds(config, state, None, pages_visited=1)
        assert not unknown.browser_egress_budget_blocked and unknown.exhausted is None
