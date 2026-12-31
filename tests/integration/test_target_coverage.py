from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.services.revision_table import LiveTable
from omnicrawler.services.run_revision_preview import summarize_target_coverage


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
