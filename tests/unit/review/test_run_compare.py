"""C-#16：``review.run_compare`` 两轮对比闭环与归属校验直接单测（本地 SQLite 状态库）。"""
from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.state import StateStore

_URL = "https://example.org/list"
_REQUEST = CrawlRequest(_URL)


def _record(rid: int, title: str) -> ExtractedRecord:
    return ExtractedRecord(_URL, "item", {"id": rid, "title": title})


def _run(state: StateStore, records: list[ExtractedRecord]) -> str:
    run_id = state.start_run("compare", "config.yaml")
    state.save_records(run_id, _REQUEST, records)
    return run_id


def test_removed_record_confirmed_between_complete_runs(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _run(state, [_record(1, "A"), _record(2, "B")])
        state.finish_run(first, "succeeded", {})
        second = _run(state, [_record(1, "A")])
        state.finish_run(second, "succeeded", {})

        report = compare_runs(state, first, second)

    assert report["removed"] == 1
    assert report["possibly_removed"] == 0
    removed = next(item for item in report["changes"] if item["change_type"] == "removed")
    assert removed["confirmed"] is True
    assert removed["identity"] == "item|id:2"


def test_unfinished_after_run_downgrades_to_possibly_removed(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _run(state, [_record(1, "A"), _record(2, "B")])
        state.finish_run(first, "succeeded", {})
        interrupted = _run(state, [_record(1, "A")])

        report = compare_runs(state, first, interrupted)

    assert report["removed"] == 0
    assert report["possibly_removed"] == 1
    pending = next(item for item in report["changes"] if item["change_type"] == "possibly_removed")
    assert pending["confirmed"] is False
    assert report["notification_summary"]["requires_review"] is True


def test_modified_record_detected_between_runs(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _run(state, [_record(1, "A")])
        state.finish_run(first, "succeeded", {})
        second = _run(state, [_record(1, "B")])
        state.finish_run(second, "succeeded", {})

        report = compare_runs(state, first, second)

    assert report["modified"] == 1
    modified = next(item for item in report["changes"] if item["change_type"] == "modified")
    assert "title" in modified["modified_fields"]


def test_unknown_run_rejected_before_comparison(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _run(state, [_record(1, "A")])
        state.finish_run(first, "succeeded", {})
        with pytest.raises(ValueError, match="运行不存在"):
            compare_runs(state, first, "missing-run")


def test_runs_of_different_tasks_rejected(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = state.start_run("alpha", "config.yaml")
        state.save_records(first, _REQUEST, [_record(1, "A")])
        state.finish_run(first, "succeeded", {})
        second = state.start_run("beta", "config.yaml")
        state.save_records(second, _REQUEST, [_record(1, "A")])
        state.finish_run(second, "succeeded", {})
        with pytest.raises(ValueError, match="不同任务"):
            compare_runs(state, first, second)


def test_partial_snapshots_keep_positive_entity_evidence_without_confirming_loss(tmp_path: Path) -> None:
    other = CrawlRequest("https://example.org/other")
    second_record = ExtractedRecord(other.url, "item", {"id": 2, "title": "two"})
    with StateStore(tmp_path / "state.sqlite3") as state:
        before = _run(state, [_record(1, "one"), _record(3, "missing")])
        state.save_records(before, other, [second_record])
        state.finish_run(before, "succeeded", {})
        after = state.start_run("compare", "config.yaml")
        # One fully observed request has no fresh entity rows. A second request
        # has a known entity, but no completed request checkpoint.
        first = FetchResult(_REQUEST, _URL, 200, {}, b"first", 0)
        second = FetchResult(other, other.url, 200, {}, b"second", 0)
        state.save_response(after, first, None)
        state.save_response(after, second, None)
        state.save_record_observation(after, first, [_record(1, "one")])
        state.track_semantic_changes(after, [second_record])
        state.finish_run(after, "succeeded", {})

        report = compare_runs(state, before, after)

    assert "observations_unverified" in report["deletion_confirmation_reasons"]
    assert [(change["change_type"], change["before"]["id"]) for change in report["changes"]] == [
        ("possibly_removed", 3),
    ]


def test_snapshot_identity_uses_declared_noise_but_rejects_conflicting_values(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("compare", "config.yaml")
        state.save_checkpoint(run, "setup", "setup", {
            "semantic_settings": {"identity_fields": ["id"], "ignored_fields": ["page_label"]},
        })
        response = FetchResult(_REQUEST, _URL, 200, {}, b"duplicate listing", 0)
        state.save_response(run, response, None)
        records = [ExtractedRecord(_URL, "item", {"id": 1, "price": 10, "page_label": label}) for label in ("A", "B")]
        state.track_semantic_changes(run, records, identity_fields=("id",), ignored_fields={"page_label"})
        state.save_record_observation(run, response, records)
        state.finish_run(run, "succeeded", {})
        assert not compare_runs(state, run, run)["changes"]

        records[1].data["price"] = 12
        state.save_record_observation(run, response, records)
        with pytest.raises(ValueError, match="冲突"):
            compare_runs(state, run, run)


def test_malformed_record_list_is_not_treated_as_an_observed_empty_page(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        before = _run(state, [_record(1, "A")])
        state.finish_run(before, "succeeded", {})
        after = state.start_run("compare", "config.yaml")
        state.save_response(after, FetchResult(_REQUEST, _URL, 200, {}, b"revisit", 0), None)
        state.save_checkpoint(after, "record_observation", _REQUEST.fingerprint, {"records": {}})
        state.finish_run(after, "succeeded", {})

        with pytest.raises(ValueError, match="观测快照"):
            compare_runs(state, before, after)


@pytest.mark.parametrize("status", ["running", "failed"])
def test_unfinished_snapshot_is_not_evidence_of_an_empty_page(tmp_path: Path, status: str) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        before = _run(state, [_record(1, "A")])
        state.finish_run(before, "succeeded", {})
        after = state.start_run("compare", "config.yaml")
        state.save_response(after, FetchResult(_REQUEST, _URL, 200, {}, b"revisit", 0), None)
        state.save_checkpoint(after, "record_observation", _REQUEST.fingerprint, {"records": []}, status=status)
        state.finish_run(after, "succeeded", {})
        report = compare_runs(state, before, after)

    assert report["removed"] == 0 and report["possibly_removed"] == 1
    assert "observations_unverified" in report["deletion_confirmation_reasons"]


@pytest.mark.parametrize(("left", "right"), [
    ({"rates": [0]}, {"rates": [False]}),
    ("100", 100),
    ({"rate": None}, {}),
    ([1, 2], [2, 1]),
    (2**53 + 1, float(2**53)),
])
def test_duplicate_values_still_reject_real_conflicts_in_collection_and_review(
    tmp_path: Path, left: object, right: object,
) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("catalog", "task.yaml")
        records = [ExtractedRecord(_URL, "item", {"id": "A", "values": value}) for value in (left, right)]
        with pytest.raises(ValueError, match="冲突"):
            state.track_semantic_changes(run, records)
        assert not state.rows("SELECT id FROM entity_observations WHERE run_id=?", (run,))

        response = FetchResult(_REQUEST, _URL, 200, {}, b"synthetic snapshot", 0)
        state.save_record_observation(run, response, records)
        state.finish_run(run, "succeeded", {})
        with pytest.raises(ValueError, match="冲突"):
            compare_runs(state, run, run)



def test_verified_projection_is_compared_even_with_complete_response_snapshots(tmp_path: Path) -> None:
    def collect(state: StateStore, *, pages: tuple[int, ...], status: str, title: str) -> str:
        run = state.start_run("compare", "config.yaml")
        state.save_checkpoint(run, "setup", "setup", {
            "semantic_settings": {"identity_fields": ["id"]}, "comparison_scope": "scope",
        })
        response = FetchResult(_REQUEST, _URL, 200, {}, b"response", 0)
        state.save_response(run, response, None)
        state.save_record_observation(run, response, [_record(1, "Web result")])
        records = [
            ExtractedRecord(_URL, "pdf_page", {"page_no": n, "pdf_record_key": str(n), "text": title if n == 1 else "B"})
            for n in pages
        ]
        state.save_records(run, _REQUEST, records, deduplicate_by=("pdf_record_key",))
        ids = state.rows("SELECT record_id FROM records WHERE run_id=?", (run,))
        state.save_checkpoint(run, "projected_records", "verified", {"record_ids": [row["record_id"] for row in ids]})
        # No host admission: this row must not be read as part of the projection.
        state.save_records(run, _REQUEST, [
            ExtractedRecord(_URL, "pdf_page", {"page_no": 9, "pdf_record_key": "9", "text": title}),
        ], deduplicate_by=("pdf_record_key",))
        state.finish_run(run, status, {})
        return run

    with StateStore(tmp_path / "state.sqlite3") as state:
        baseline = collect(state, pages=(1, 2), status="succeeded", title="A")
        partial = collect(state, pages=(1,), status="partial_success", title="A revised")
        success = collect(state, pages=(), status="succeeded", title="none")
        partial_report = compare_runs(state, baseline, partial)
        success_report = compare_runs(state, baseline, success)

    assert partial_report["removed"] == 0
    assert partial_report["possibly_removed"] == 1
    assert partial_report["modified"] == 1
    by_type = {change["change_type"]: change for change in partial_report["changes"]}
    assert by_type["modified"]["before"]["page_no"] == 1
    assert by_type["possibly_removed"]["before"]["page_no"] == 2
    assert not by_type["possibly_removed"]["confirmed"]
    assert by_type["possibly_removed"]["confirmation_reason"] == "projected_source_coverage_unverified"
    assert success_report["possibly_removed"] == 2
    assert not success_report["removed"]
    assert not success_report["deletion_confirmation_reasons"]


def test_legacy_pdf_fallback_never_confirms_deletion_after_projection_is_disabled(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        before = _run(state, [
            ExtractedRecord(_URL, "pdf_page", {"page_no": 1, "pdf_record_key": "old", "text": "page"}),
        ])
        state.save_checkpoint(before, "pdf", "pdf", {"main_records": {"mode": "pages", "records": 1}})
        state.finish_run(before, "succeeded", {})
        after = _run(state, [])
        state.finish_run(after, "succeeded", {})
        report = compare_runs(state, before, after)

    assert report["removed"] == 0
    assert report["possibly_removed"] == 1
