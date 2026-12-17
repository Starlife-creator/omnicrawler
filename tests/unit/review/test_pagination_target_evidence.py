import pytest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.state import StateStore

_ROOT = CrawlRequest("https://owned.invalid/list")
_NEXT = CrawlRequest("https://owned.invalid/list?page=2")
_PEER = CrawlRequest("https://owned.invalid/peer")


def _observe(state, run, request, ids=()):
    records = [ExtractedRecord(request.url, "item", {"id": key}) for key in ids]
    result = FetchResult(request, request.url, 200, {"content-type": "application/json"}, b"{}", 0)
    state.save_response(run, result, None)
    state.save_records(run, request, records)
    state.save_record_observation(run, result, records)


def _start(state):
    run = state.start_run("owned", "owned-task.yaml", task_id="owned-k42")
    state.save_checkpoint(run, "setup", "setup", {"comparison_scope": "7" * 64})
    return run


@pytest.mark.parametrize(("case", "reason"), [
    ("legacy_missing", "pagination_target_unverified"),
    ("legacy_ambiguous", "pagination_target_unverified"),
    ("legacy_untyped", "pagination_target_unverified"),
    ("explicit_nonfingerprint", "pagination_target_unverified"),
    ("legacy_one_verified", None),
    ("legacy_one_unobserved", "pagination_target_unobserved"),
    ("explicit_verified", None),
    ("explicit_other_run", "pagination_target_unobserved"),
    ("explicit_null_observed", "pagination_target_unverified"),
    ("explicit_bad_parent_observed", "pagination_target_unverified"),
    ("ordinary_link", None),
])
def test_declared_next_step_needs_identified_same_run_observation(tmp_path, case, reason):
    with StateStore(tmp_path / "owned-state.sqlite3") as state:
        before = _start(state)
        _observe(state, before, _ROOT, (1, 2))
        state.finish_run(before, "succeeded", state.stats(before))
        after = _start(state)
        _observe(state, after, _ROOT, (1,))
        edges = [] if case == "legacy_missing" else [_NEXT]
        if case in {"legacy_ambiguous", "explicit_verified"}:
            edges.append(_PEER)
        state.save_discovery_edges(after, _ROOT.fingerprint, [
            {"fingerprint": edge.fingerprint, "parent_fingerprint": _ROOT.fingerprint, "decision": "depth_limit"}
            for edge in edges
        ])
        step = {"stop_reason": "depth_limit" if case == "ordinary_link" else "next_request_generated",
                "discovered": True if case == "legacy_untyped" else 1}
        if case.startswith("explicit_"):
            step["next_request_sha256"] = "missing-old-identity" if case == "explicit_nonfingerprint" else _NEXT.fingerprint
        if case == "explicit_null_observed":
            step["next_request_sha256"] = None
        parent = "not-a-request-fingerprint" if case == "explicit_bad_parent_observed" else _ROOT.fingerprint
        state.save_checkpoint(after, "discover", "step:" + parent, step)
        if case in {
            "legacy_one_verified", "legacy_ambiguous", "legacy_untyped", "explicit_verified",
            "explicit_null_observed", "explicit_bad_parent_observed",
        }:
            _observe(state, after, _NEXT)
        if case == "legacy_ambiguous":
            _observe(state, after, _PEER)
        if case == "explicit_other_run":
            unrelated = _start(state)
            _observe(state, unrelated, _NEXT)
            state.finish_run(unrelated, "succeeded", state.stats(unrelated))
        state.finish_run(after, "succeeded", state.stats(after))

        report = compare_runs(state, before, after)
        assert report["after_run_status"] == "succeeded"
        assert report["deletion_confirmation_reasons"] == ([reason] if reason else [])
        assert (report["removed"], report["possibly_removed"]) == ((0, 1) if reason else (1, 0))
        assert report["changes"][0]["confirmed"] is (reason is None)
        assert not state.rows("SELECT 1 FROM export_commits")
