"""Check the mandatory quality report's count and score contracts without disk writes."""
from __future__ import annotations

import json
import math
from pathlib import PurePosixPath
from types import SimpleNamespace
from unittest.mock import patch

from omnicrawler.quality import quality_report as qr


def test_quality_report_exact_pair_and_assessed_score_rollup():
    class InMemoryOutput:
        def mkdir(self, *, parents, exist_ok):
            assert parents and exist_ok

        def __truediv__(self, name):
            return PurePosixPath("/owned-memory-output") / name

    calls = []
    written = {}
    score_orders = []
    config = SimpleNamespace(project_name="owned-report", section=lambda _section: {})
    ordered_scores = (0.2, -0.0, 0.9)
    observed_order = tuple(value.hex() for value in ordered_scores)

    def rows(sql, params):
        assert params == ("owned-run",) and "FROM semantic_changes" in sql
        calls.append("baseline" if "baseline=1" in sql else "changes")
        return []

    def quality_stats(run_id):
        assert run_id == "owned-run"
        calls.append("quality")
        return []

    def observed_fsum(values):
        ordered = tuple(values)
        score_orders.append(tuple(value.hex() for value in ordered))
        return math.fsum(ordered)

    state = SimpleNamespace(rows=rows, quality_stats=quality_stats)
    cases = (
        ({"dedup_compared": False}, 0, 0),
        ({"dedup_compared": True, "dedup_pair_checks": 0}, 1, 0),
        ({"dedup_compared": True, "dedup_pair_checks": 3}, 1, 3),
        ({"dedup_compared": True, "dedup_pair_checks": False}, 1, None),
        ({"dedup_compared": True, "dedup_pair_checks": -1}, 1, None),
        ({"dedup_compared": True}, 1, None),
    )
    with (
        patch.object(qr, "math", SimpleNamespace(isfinite=math.isfinite, fsum=observed_fsum)),
        patch.object(qr, "utcnow", lambda: "2026-12-17T00:00:00+00:00"),
        patch.object(qr, "atomic_write", lambda path, data: written.__setitem__(path.name, data)),
    ):
        for pair, compared, checks in cases:
            evidence = [
                {"_quality": {"score": "0.2", "review_required": True}},
                {"_quality": {"score": -0.0, **pair}, "_entity_resolution": [{}]},
                {"_quality": {"score": 0.9}},
                {"_quality": {"score": True}},
                {"_quality": {"score": 0.8, "assessment": "unassessed"}},
                "not-a-mapping",
            ]
            report = qr.build_quality_report(
                config, state, "owned-run", parsed_evidence=evidence,
                parsed_data=[{"example": "owned@example.invalid"}], output_dir=InMemoryOutput(),
            )
            assert report["records"] == 6 and report["skipped_malformed"] == 1
            assert report["scored_records"] == 3 and report["unscored_records"] == 3
            assert report["average_quality_score"] == round(math.fsum(ordered_scores) / 3, 4)
            assert report["dedup_compared"] == compared
            assert type(report["dedup_pair_checks"]) is type(checks) and report["dedup_pair_checks"] == checks
            assert report["review_required"] == 1 and report["entities_resolved"] == 1
            assert report["semantic_drift"] == {"status": "no_contract", "findings": []}
            assert report["pii_candidates"] == {"email": 1, "phone": 0, "id_card_candidate": 0}
            assert set(written) == {"quality_report.json", "quality_report.html"}
            assert json.loads(written["quality_report.json"]) == {
                key: value for key, value in report.items() if key != "files"
            }
            assert calls[-3:] == ["changes", "baseline", "quality"]
    assert score_orders == [observed_order] * len(cases)
