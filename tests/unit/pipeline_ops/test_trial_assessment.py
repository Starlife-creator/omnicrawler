"""Trial assessment counts retained records, not pre-dedup quality totals."""
from __future__ import annotations

from omnicrawler.pipeline_ops.trial import assess_trial


class _Config:
    def section(self, name: str):
        return {"extract": {"fields": {"sku": {"required": True}}}} if name == "extract" else {}


def _result() -> dict:
    return {"status": "succeeded", "errors": 0, "failed": 0, "processed": 1, "records": 3,
            "quality": [{"field_name": "sku", "present": 4, "valid": 4}]}


def test_retained_coverage_matches_even_when_raw_quality_counts_deduped_rows() -> None:
    coverage = {"records": 3, "fields": [{"required": True, "valid": 3}]}
    assert assess_trial(_Config(), _result(), [{"content_sha256": "x"}], True, coverage=coverage) == "matched"


def test_retained_coverage_still_rejects_missing_required_values() -> None:
    coverage = {"records": 3, "fields": [{"required": True, "valid": 2}]}
    assert assess_trial(_Config(), _result(), [{"content_sha256": "x"}], True, coverage=coverage) == "missing_required"
