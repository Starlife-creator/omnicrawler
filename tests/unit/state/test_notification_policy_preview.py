"""Synthetic, single-entity notification replays; no database or transport."""
import json
import sqlite3
from copy import deepcopy

import pytest

from omnicrawler.state.record_notification_policy import preview_notification_policy


def row(seconds, value):
    return {"observed_at": f"2026-01-01T00:{seconds // 60:02}:{seconds % 60:02}Z", "data": {"price": value}}


def test_independent_baselines_threshold_and_cooldown_boundary(monkeypatch):
    def forbid(*args, **kwargs):
        pytest.fail("preview must not open a database")

    monkeypatch.setattr(sqlite3, "connect", forbid)
    previous = {"fields": {"price": {"minimum_absolute_change": 5}}}
    proposed = {"fields": {"price": {"minimum_absolute_change": 10}}, "cooldown_seconds": 60}
    history = [row(t, v) for t, v in [(0, 100), (1, 95), (2, 90), (3, 75), (62, 75)]]
    original = deepcopy((history, previous, proposed))
    report = preview_notification_policy(history, previous, proposed)
    assert (history, previous, proposed) == original
    assert report["counts"] == {
        "previous": {"would_send": 3, "suppressed": 1, "insufficient_evidence": 1},
        "proposed": {"would_send": 2, "suppressed": 2, "insufficient_evidence": 1},
    }
    assert [d["proposed"]["reason"] for d in report["decisions"]] == [
        "baseline_only", "below_absolute_threshold", "", "cooldown", "",
    ]
    assert [d["previous"]["status"] for d in report["decisions"]] == [
        "insufficient_evidence", "would_send", "would_send", "would_send", "suppressed",
    ]


def test_confirmation_and_no_fixture_values_in_report():
    history = [row(0, 10), row(1, 15), row(2, 15.0)]
    for obs in history:
        obs["data"]["title"] = "synthetic-private-marker"
    report = preview_notification_policy(history, {}, {"confirmations": 2})
    assert report["decisions"][1]["proposed"] == {"status": "suppressed", "reason": "awaiting_confirmation"}
    assert report["decisions"][2]["proposed"]["status"] == "would_send"
    assert report["decisions"][2]["previous"]["reason"] == "no_change"
    assert "synthetic-private-marker" not in json.dumps(report)


def test_policy_specific_missing_numeric_evidence_and_empty_input():
    report = preview_notification_policy([row(0, 0), row(1, 4), row(2, None)], {},
                                         {"fields": {"price": {"minimum_relative_change": 0.5}}})
    for index, reason in [(1, "relative_baseline_zero"), (2, "numeric_value_unavailable")]:
        assert report["decisions"][index]["previous"]["status"] == "would_send"
        assert report["decisions"][index]["proposed"] == {"status": "insufficient_evidence", "reason": reason}
    empty = preview_notification_policy([], {}, {})
    assert empty["decisions"] == [] and empty["reason"] == "no_observations"
    assert not any(empty["counts"]["previous"].values())


@pytest.mark.parametrize(("bad", "reason"), [
    ({"observed_at": "2026-01-01T00:00:02Z"}, "missing_record_data"),
    ({"data": {"price": 55}}, "invalid_observed_at"),
    (row(0, 55), "out_of_order"),
])
def test_incomplete_history_never_guesses_after_gap(bad, reason):
    report = preview_notification_policy([row(1, 50), bad, row(3, 60)], {}, {})
    for label in ("previous", "proposed"):
        assert report["decisions"][1][label] == {"status": "insufficient_evidence", "reason": reason}
        assert report["decisions"][2][label] == {"status": "insufficient_evidence", "reason": "incomplete_history"}


def test_invalid_policy_rejected_even_without_history():
    with pytest.raises(ValueError, match="proposed"):
        preview_notification_policy([], {}, {"cooldown_seconds": -1})
