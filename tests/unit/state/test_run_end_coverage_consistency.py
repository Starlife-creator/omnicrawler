import pytest

from omnicrawler.state.state_store_discovery import run_end_coverage

_RUN = "owned-historical-run"
_EXHAUSTED = "observed_paths_exhausted"


@pytest.mark.parametrize("adverse", [
    "known_discovery_gaps", "workspace_unfinished_requests", "failed_discovery_steps", "historical_gap_paths",
])
def test_adverse_count_contradicts_exhausted_and_takes_priority(adverse):
    snapshot = {"run_id": _RUN, "observed_traversal": _EXHAUSTED,
                adverse: 1, "unrecorded_discovery_steps": 2, "site_coverage": "ignored"}
    assert run_end_coverage({"coverage": snapshot}, _RUN) == {
        "observed_traversal": "partial", "site_coverage": "unknown",
        adverse: 1, "unrecorded_discovery_steps": 2,
    }
    assert snapshot["observed_traversal"] == _EXHAUSTED


def test_unrecorded_steps_alone_contradict_exhausted_but_do_not_prove_partial():
    snapshot = {"run_id": _RUN, "observed_traversal": _EXHAUSTED, "unrecorded_discovery_steps": 2,
                "known_discovery_gaps": 0}
    assert run_end_coverage({"coverage": snapshot}, _RUN) == {
        "observed_traversal": "unknown", "site_coverage": "unknown",
        "unrecorded_discovery_steps": 2, "known_discovery_gaps": 0,
    }


@pytest.mark.parametrize(("declared", "counts", "retained"), [
    (_EXHAUSTED, {"known_discovery_gaps": 0, "unrecorded_discovery_steps": 0},
     {"known_discovery_gaps": 0, "unrecorded_discovery_steps": 0}),
    (_EXHAUSTED, {}, {}),  # Accepted legacy exhaustion with no contradictory recorded fact.
    (_EXHAUSTED, {"known_discovery_gaps": True, "failed_discovery_steps": -1,
                  "workspace_unfinished_requests": "2", "historical_gap_paths": 1.0}, {}),
    ("partial", {"unrecorded_discovery_steps": 1}, {"unrecorded_discovery_steps": 1}),
    ("partial", {}, {}),
    ("unknown", {"known_discovery_gaps": 1}, {"known_discovery_gaps": 1}),
    ("unknown", {}, {}),
])
def test_compatible_summary_states_stay_as_recorded(declared, counts, retained):
    snapshot = {"run_id": _RUN, "observed_traversal": declared, **counts}
    assert run_end_coverage({"coverage": snapshot}, _RUN) == {
        "observed_traversal": declared, "site_coverage": "unknown", **retained,
    }


@pytest.mark.parametrize("snapshot", [
    None,
    {"run_id": "different-owned-run", "observed_traversal": _EXHAUSTED, "historical_gap_paths": 9},
])
def test_missing_or_other_run_snapshot_cannot_claim_coverage(snapshot):
    assert run_end_coverage({"coverage": snapshot}, _RUN) == {
        "observed_traversal": "unknown", "site_coverage": "unknown",
    }
