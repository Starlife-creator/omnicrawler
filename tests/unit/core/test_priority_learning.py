"""Visible-feature online ranking stays deterministic and never reads visited content."""
from __future__ import annotations

import pytest

from omnicrawler.core.priority_learning import PriorityLearning, visible_features


def test_features_use_only_pre_visit_url_anchor_and_ignore_values_and_ids():
    first = visible_features("https://example.test/catalog/rare/123?token=secret", "Read entry", 1)
    second = visible_features("https://example.test/catalog/rare/456?token=other", "Read entry", 1)
    assert first == second
    assert "secret" not in " ".join(first)
    assert "123" not in " ".join(first)
    assert "anchor:read" in first and "seg:rare" in first and "depth:1" in first
    assert "param:token" in first


def test_zero_yield_demotes_observed_branch_before_unseen_branch():
    model = PriorityLearning()
    low = visible_features("https://example.test/catalog/old/1", "Menu", 1)
    high = visible_features("https://example.test/catalog/real/1", "Entry", 1)
    assert model.predict(low) == model.predict(high) == 0.5
    error = model.observe(low, 0)
    assert error == -0.5
    assert model.predict(high) > model.predict(low)
    assert model.last_reward == 0


def test_positive_yield_promotes_branch_bounded_and_reports_error():
    model = PriorityLearning()
    high = visible_features("https://example.test/catalog/real/1", "Entry", 1)
    low = visible_features("https://example.test/catalog/old/1", "Menu", 1)
    model.observe(low, 0)
    before = model.predict(high)
    model.observe(high, 2)
    assert model.predict(high) > before
    assert -4.0 <= model.predict(high) <= 4.0
    receipt = model.receipt()
    assert receipt["observations"] == 2
    assert receipt["mean_absolute_error"] > 0
    assert receipt["uses_visited_content_as_feature"] is False


class _Record:
    def __init__(self, data, evidence=None):
        self.data = data
        self.evidence = evidence


def test_new_entities_count_business_keys_not_content_revisions():
    model = PriorityLearning()
    assert model.count_new_entities([_Record({"sku": "S0", "price": "1"})], ("sku",), 1) == 1
    assert model.count_new_entities([_Record({"sku": "S0", "price": "99"})], ("sku",), 1) == 0
    assert model.count_new_entities([_Record({"sku": "S1", "price": "20"})], ("sku",), 1) == 1
    assert model.count_new_entities([_Record({"sku": "", "price": "5"})], ("sku",), 0) == 0
    assert model.count_new_entities([_Record({"sku": "S2", "price": "30"})], (), 1) == 1
    assert model.count_new_entities([_Record({"sku": "S4"}, {"_quality": {"review_required": True}})], (),
                                    1) == 0
    assert model.count_new_entities([_Record({"sku": "S3"}, {"_quality": {"review_required": True}})],
                                    ("sku",), 1) == 0
    assert model.count_new_entities([_Record({"category": "missing-keys"})], ("sku", "price"), 1) == 0
    assert model.receipt()["seen_entities"] == 2


def test_entity_tracking_truncation_is_conservative_no_fallback_rewards():
    model = PriorityLearning()
    model._entity_limit = 1
    assert model.count_new_entities([_Record({"sku": "S0"})], ("sku",), 1) == 1
    assert model.count_new_entities([_Record({"sku": "S1"})], ("sku",), 3) == 0
    assert model.count_new_entities([_Record({"sku": "S1"})], ("sku",), 3) == 0
    assert model.receipt()["entity_tracking_truncated"] is True


@pytest.mark.parametrize("reward", [-1, True, 1.5, "2", None])
def test_rejects_non_count_rewards(reward):
    with pytest.raises(ValueError):
        PriorityLearning().observe(("seg:item",), reward)
