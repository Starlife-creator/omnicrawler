from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.services.revision_table import LiveTable
from omnicrawler.services.run_revision_preview import (
    plan_target_gap_fetch,
    preview_target_revision,
    summarize_target_coverage,
)


def _table(tmp_path: Path) -> LiveTable:
    table = LiveTable(tmp_path / "live.sqlite3")
    table.init([
        {"entity": "e0", "fields": {"year": 1850, "category": "painting", "score": 0}},
        {"entity": "e1", "fields": {"year": 1850, "category": "sculpture", "score": 1}},
        {"entity": "e2", "fields": {"year": 1851, "category": "painting", "score": 2}},
        {"entity": "e3", "fields": {"year": 1950, "category": "sculpture", "score": 3}},
        {"entity": "e4", "fields": {"category": "painting", "score": 4}},
        {"entity": "e5", "fields": {"year": "1860", "category": "print", "score": 5}},
        {"entity": "e6", "fields": {"year": 1860, "score": 6}},
        {"entity": "e7", "fields": {"year": 1865, "category": "photo", "score": 7}},
    ])
    return table


def test_target_coverage_reports_category_gaps_and_unknown_policy(tmp_path: Path) -> None:
    table = _table(tmp_path)
    required = ["painting", "sculpture", "print", "photo", "drawing"]
    report = summarize_target_coverage(
        table, year_field="year", year_min=1800, year_max=1899,
        category_field="category", categories=required, include_unknown_year=False,
    )
    assert report["eligible_count"] == 6 and report["missing_categories"] == ["drawing"]
    assert report["categories_required"] == {"painting": 2, "sculpture": 1, "print": 1, "photo": 1, "drawing": 0}
    assert report["unknown_year_count"] == 1 and report["excluded_year_count"] == 1
    assert report["unknown_category_count"] == 1
    assert report["scope_digest"] and report["other_categories"] == {}

    included = summarize_target_coverage(
        table, year_field="year", year_min=1800, year_max=1899,
        category_field="category", categories=required, include_unknown_year=True,
    )
    assert included["eligible_count"] == 7 and included["categories_required"]["painting"] == 3
    assert included["missing_categories"] == ["drawing"] and included["excluded_year_count"] == 1


def test_target_coverage_uses_one_watermark_snapshot(tmp_path: Path) -> None:
    table = _table(tmp_path)
    required = ["painting", "sculpture", "print", "photo", "drawing"]
    before = summarize_target_coverage(
        table, year_field="year", year_min=1800, year_max=1899,
        category_field="category", categories=required, include_unknown_year=True, as_of=1,
    )
    table.apply([{"entity": "e4", "version": 2, "fields": {"year": 1870, "category": "drawing", "score": 4}}])
    old = summarize_target_coverage(
        table, year_field="year", year_min=1800, year_max=1899,
        category_field="category", categories=required, include_unknown_year=True, as_of=1,
    )
    for key in ("eligible_count", "categories_required", "missing_categories", "unknown_year_count",
                "excluded_year_count", "unknown_category_count", "as_of"):
        assert old[key] == before[key]
    assert old["watermark"] == 2 and old["as_of"] == 1
    assert old["missing_categories"] == ["drawing"] and old["unknown_year_count"] == 1
    latest = summarize_target_coverage(
        table, year_field="year", year_min=1800, year_max=1899,
        category_field="category", categories=required, include_unknown_year=True,
    )
    assert latest["missing_categories"] == [] and latest["categories_required"]["drawing"] == 1


def test_target_coverage_rejects_invalid_scope(tmp_path: Path) -> None:
    table = _table(tmp_path)
    with pytest.raises(ValueError, match="区间"):
        summarize_target_coverage(table, year_field="year", year_min=1900, year_max=1800,
                                  category_field="category", categories=["painting"])
    with pytest.raises(ValueError, match="为空"):
        summarize_target_coverage(table, year_field="year", year_min=1800, year_max=1899,
                                  category_field="category", categories=[])
    with pytest.raises(ValueError, match="重复"):
        summarize_target_coverage(table, year_field="year", year_min=1800, year_max=1899,
                                  category_field="category", categories=["painting", "painting"])


def _target(categories: list[str]) -> dict[str, object]:
    return {"year_field": "year", "year_min": 1800, "year_max": 1899,
            "category_field": "category", "categories": categories}


def test_preview_target_revision_reports_new_and_carried_gaps(tmp_path: Path) -> None:
    table = _table(tmp_path)
    old = _target(["painting", "sculpture", "print"])
    new = _target(["painting", "sculpture", "print", "photo", "drawing"])
    report = preview_target_revision(table, old_target=old, new_target=new)
    assert report["status"] == "target_revision_preview" and report["changed"] is True
    assert report["old"]["eligible_count"] == report["new"]["eligible_count"]
    assert report["old"]["missing_categories"] == [] and report["new"]["missing_categories"] == ["drawing"]
    assert report["newly_required"] == ["drawing", "photo"]
    assert report["newly_missing"] == ["drawing"] and report["carried_missing"] == []
    assert report["resolved_missing"] == [] and report["applied"] is False

    smaller = _target(["painting", "sculpture", "print", "photo"])
    full = _target(["painting", "sculpture", "print", "photo", "drawing"])
    carried = preview_target_revision(table, old_target=full, new_target=smaller)
    assert carried["old"]["missing_categories"] == ["drawing"]
    assert carried["resolved_missing"] == ["drawing"] and carried["carried_missing"] == []
    same = preview_target_revision(table, old_target=full, new_target=full)
    assert same["changed"] is False and same["missing_categories"] == ["drawing"]


def test_preview_target_revision_rejects_invalid_spec(tmp_path: Path) -> None:
    table = _table(tmp_path)
    spec = _target(["painting"])
    with pytest.raises(ValueError, match="字段无效"):
        preview_target_revision(table, old_target={**spec, "extra": 1}, new_target=spec)
    with pytest.raises(ValueError, match="对象"):
        preview_target_revision(table, old_target="bad", new_target=spec)  # type: ignore[arg-type]


def test_plan_target_gap_fetch_only_missing_approved_within_budget(tmp_path: Path) -> None:
    table = _table(tmp_path)
    old = _target(["painting", "sculpture", "print"])
    new = _target(["painting", "sculpture", "print", "photo", "drawing"])
    sources = {"drawing": "https://example.test/drawing", "painting": "https://example.test/painting"}
    plan = plan_target_gap_fetch(table, old_target=old, new_target=new, sources=sources,
                                 approved=["drawing"], budget=1)
    assert plan["missing_categories"] == ["drawing"] and plan["approved_missing"] == ["drawing"]
    assert plan["missing_without_approval"] == [] and plan["missing_without_source"] == []
    assert plan["requests_planned"] == 1 and plan["budget"] == 1 and plan["within_budget"] is True
    assert plan["gaps"] == {"drawing": "https://example.test/drawing"}
    assert plan["ready_to_fetch"] is True and plan["complete_plan"] is True and plan["applied"] is False

    budget_zero = plan_target_gap_fetch(table, old_target=old, new_target=new, sources=sources,
                                        approved=["drawing"], budget=0)
    assert budget_zero["within_budget"] is False and budget_zero["gaps"] == {}
    assert budget_zero["ready_to_fetch"] is False and budget_zero["complete_plan"] is False

    no_source = plan_target_gap_fetch(table, old_target=old, new_target=new, sources={},
                                      approved=["drawing"], budget=1)
    assert no_source["approved_without_source"] == ["drawing"] and no_source["gaps"] == {}
    assert no_source["ready_to_fetch"] is False and no_source["complete_plan"] is False

    wider = _target(["painting", "sculpture", "print", "photo", "drawing", "newcat"])
    partial = plan_target_gap_fetch(table, old_target=old, new_target=wider,
                                    sources={**sources, "newcat": "https://example.test/newcat"},
                                    approved=["drawing"], budget=2)
    assert partial["missing_categories"] == ["drawing", "newcat"]
    assert partial["missing_without_approval"] == ["newcat"] and partial["complete_plan"] is False
    assert partial["ready_to_fetch"] is True and partial["requests_planned"] == 1
    with pytest.raises(ValueError, match="仍缺"):
        plan_target_gap_fetch(table, old_target=old, new_target=new, sources=sources,
                              approved=["painting"], budget=1)
