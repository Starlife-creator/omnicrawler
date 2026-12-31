from __future__ import annotations

import pytest

from omnicrawler.services.run_revision_preview import summarize_drop_evidence


def _base() -> set[str]:
    return {f"e-{i:04d}" for i in range(1000)}


def test_same_forty_percent_drop_has_four_evidence_categories() -> None:
    base = _base()
    missing = {f"e-{i:04d}" for i in range(400)}
    candidate = base - missing
    for name in ("pagination_failure", "filter_switch", "true_change"):
        result = summarize_drop_evidence(base, candidate, {name: missing})
        assert result["net_drop"] == 400 and result["missing_count"] == 400
        assert result["evidence_coverage"] == "complete"
        assert result["causes"][name]["exclusive_count"] == 400
        assert result["mixed_count"] == result["unexplained_count"] == 0
        assert result["interpretation"] == "evidence_category_not_causality"

    ids = sorted(missing)
    p_ex, f_ex, t_ex = set(ids[0:90]), set(ids[90:180]), set(ids[180:270])
    p_f, f_t = set(ids[270:370]), set(ids[370:400])
    mixed = summarize_drop_evidence(base, candidate, {
        "pagination_failure": p_ex | p_f,
        "filter_switch": f_ex | p_f | f_t,
        "true_change": t_ex | f_t,
    })
    assert mixed["causes"]["pagination_failure"]["exclusive_count"] == 90
    assert mixed["causes"]["filter_switch"]["exclusive_count"] == 90
    assert mixed["causes"]["true_change"]["exclusive_count"] == 90
    assert mixed["mixed_count"] == 130 and mixed["unexplained_count"] == 0
    assert mixed["covered_count"] == 400


def test_partial_evidence_is_not_reported_as_complete() -> None:
    base = _base()
    missing = {f"e-{i:04d}" for i in range(400)}
    result = summarize_drop_evidence(base, base - missing, {"pagination_failure": set(sorted(missing)[:200])})
    assert result["evidence_coverage"] == "partial"
    assert result["covered_count"] == 200 and result["unexplained_count"] == 200


def test_frozen_selection_details_keep_missing_added_and_unknown_states() -> None:
    base = _base()
    missing = {f"e-{i:04d}" for i in range(400)}
    candidate = (base - missing) | {"new-1"}
    selected = set(sorted(missing)[:5]) | {"new-1", "e-9999"}
    result = summarize_drop_evidence(
        base, candidate, {"pagination_failure": missing}, selected_ids=selected, detail_limit=3,
    )
    block = result["selected"]
    assert block["count"] == 7 and block["missing_count"] == 5
    assert block["exclusive_counts"]["pagination_failure"] == 5
    assert block["details_truncated"] is True and len(block["details"]) == 3
    full = summarize_drop_evidence(
        base, candidate, {"pagination_failure": missing}, selected_ids=selected, detail_limit=7,
    )["selected"]["details"]
    states = {item["entity"]: item["status"] for item in full}
    assert states["new-1"] == "added" and states["e-9999"] == "not_in_base"
    assert all(states[entity] == "pagination_failure" for entity in sorted(missing)[:5])


def test_drop_inputs_reject_strings() -> None:
    with pytest.raises(ValueError, match="实体列表"):
        summarize_drop_evidence("not-a-list", set(), {"pagination_failure": []})
