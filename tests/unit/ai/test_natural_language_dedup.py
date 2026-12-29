"""Requested dedup keys reach the draft and the GUI configuration."""
from __future__ import annotations

from omnicrawler.gui.core.config_model import CrawlConfig
from omnicrawler.services.natural_language_task import compile_natural_language


def test_requested_dedup_key_is_kept_and_applied_to_gui_draft_config() -> None:
    draft = compile_natural_language("抓取商品的 sku、title、price、stock，按 sku 去重，输出 CSV")
    assert draft.task.fields == ("sku", "title", "price", "stock")
    assert draft.task.deduplicate_by == ("sku",)
    assert any("去重键" in decision for decision in draft.task.decisions)
    config = CrawlConfig()
    config.set_draft_goal(draft.task)
    assert config.passthrough["extract"]["deduplicate_by"] == ["sku"]
    assert draft.task.confirmation()["去重键"] == ["sku"]


def test_unknown_dedup_key_is_reported_instead_of_silently_dropped() -> None:
    draft = compile_natural_language("抓取商品的 title 和 price，按 sku 去重，输出 CSV")
    assert draft.task.deduplicate_by == ()
    assert any("sku" in warning and "去重键" in warning for warning in draft.task.warnings)
