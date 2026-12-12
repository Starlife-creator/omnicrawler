"""The observation contract is opt-in; snapshot semantics must not change."""
from __future__ import annotations

import pytest

from omnicrawler.quality.semantic_changes import (
    ObservedFieldChange,
    classify_observed_fields,
    compare_record_data,
)


def test_partial_observation_retains_real_values_and_changes_without_deletions():
    before = {"id": 1, "price": 0, "stock": False, "note": None, "noise": "-"}
    after = {"id": 1, "price": 1, "new": None}
    raw = compare_record_data(before, after, identity="X", ignored_fields={"noise"})
    observed = classify_observed_fields(raw)
    assert isinstance(observed, ObservedFieldChange)
    assert observed.change_type == "modified" and observed.modified_fields == ("price",)
    assert observed.unobserved_fields == ("note", "stock") and observed.unknown_fields == ("new",)
    assert observed.added_fields == observed.removed_fields == ()
    assert observed.after is after and observed.before is before
    assert after == {"id": 1, "price": 1, "new": None}
    assert raw.removed_fields == ("note", "stock") and raw.added_fields == ("new",)
    assert "unobserved_fields" not in raw.to_dict()


@pytest.mark.parametrize(("prior", "new", "changed"), [
    (False, 0, True), (0, False, True), (None, 0, True), (False, None, True),
    (None, None, False), (0, 0.0, False), (" a  b ", "a b", False),
])
def test_reobservation_counts_only_verified_changes(prior, new, changed):
    before, after = {"id": 1}, {"id": 1, "stock": new}
    raw = compare_record_data(before, after)
    observed = classify_observed_fields(raw, earlier_values={"stock": prior})
    assert isinstance(observed, ObservedFieldChange)
    assert observed.change_type == ("modified" if changed else "unchanged")
    assert observed.modified_fields == (("stock",) if changed else ())
    assert observed.observed_again_after_gap == ("stock",)
    assert observed.unknown_fields == observed.added_fields == observed.removed_fields == ()
    assert "stock" not in observed.before and observed.after is after


def test_coverage_gaps_do_not_create_a_change_or_override_a_current_value():
    only_missing = compare_record_data({"id": 1, "stock": False}, {"id": 1})
    observed = classify_observed_fields(only_missing)
    assert isinstance(observed, ObservedFieldChange)
    assert observed.change_type == "unchanged" and observed.unobserved_fields == ("stock",)
    mixed = compare_record_data({"id": 1, "price": 6}, {"id": 1, "price": 6, "stock": None})
    without_proof = classify_observed_fields(mixed, earlier_values={"price": 3})
    assert isinstance(without_proof, ObservedFieldChange)
    assert without_proof.change_type == "unchanged" and without_proof.unknown_fields == ("stock",)


@pytest.mark.parametrize(("before", "after"), [
    (None, {"id": 1}), ({"id": 1}, None),
    ({"id": 1, "stock": False}, {"id": 1, "stock": None}), ({"id": 1}, {"id": 1}),
])
def test_explicit_values_and_whole_rows_keep_their_existing_contract(before, after):
    result = compare_record_data(before, after)
    assert classify_observed_fields(result, earlier_values={"stock": 3}) is result
