"""A corrupted response checkpoint must not turn into a partial drift comparison."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import AppConfig
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.quality.quality_report import build_quality_report, notifiable_drift
from omnicrawler.quality.semantic_changes import DRIFT_MIN_RECORDS
from omnicrawler.state import StateStore


def _run(state: StateStore, config: AppConfig, amount: int) -> tuple[str, FetchResult, list[ExtractedRecord]]:
    run_id = state.start_run(config.project_name, str(config.path), task_id="drift")
    state.save_checkpoint(run_id, "setup", "setup", {"comparison_scope": "amount-schema"})
    request = CrawlRequest("https://example.test/items")
    response = FetchResult(request, request.url, 200, {}, str(amount).encode(), 0)
    records = [
        ExtractedRecord(request.url, "item", {"amount": amount, "id": index})
        for index in range(DRIFT_MIN_RECORDS + 1)
    ]
    assert state.save_response(run_id, response, None)
    state.save_records(run_id, request, records)
    state.save_record_observation(run_id, response, records)

    # A real, unchanged response that contains no items still contributes coverage.
    request = CrawlRequest("https://example.test/empty")
    empty = FetchResult(request, request.url, 200, {}, b"[]", 0)
    state.save_response(run_id, empty, None)
    state.save_record_observation(run_id, empty, [])
    state.finish_run(run_id, "succeeded", {})
    return run_id, response, records


@pytest.mark.parametrize("target", ["baseline", "current"])
@pytest.mark.parametrize(
    "corruption",
    ["non_object", "missing_data", "non_object_data", "non_list_records"],
)
def test_malformed_observation_blocks_drift_without_misclassifying_empty_response(
    tmp_path: Path, target: str, corruption: str,
) -> None:
    config = AppConfig(
        tmp_path / "task.yaml", tmp_path,
        {"project": {"name": "drift"}, "extract": {"fields": {"amount": {"type": "number"}}}},
        tmp_path,
    )
    with StateStore(tmp_path / "state.sqlite") as state:
        baseline = _run(state, config, 1)
        current = _run(state, config, 100)
        baseline_id, current_id = baseline[0], current[0]
        original = build_quality_report(config, state, current_id)
        assert original["semantic_drift"]["status"] == "compared"
        assert original["semantic_drift"]["comparison_population"] == {
            "baseline": "response_observations", "current": "response_observations",
        }
        assert [item["kind"] for item in notifiable_drift(original)] == ["magnitude"]

        target_id, response, records = baseline if target == "baseline" else current
        key = response.request.fingerprint
        checkpoint = state.checkpoint(target_id, "record_observation", key)
        assert checkpoint is not None
        payload = checkpoint["payload"]
        if corruption == "non_list_records":
            payload["records"] = {}
        else:
            payload["records"][0] = {
                "non_object": "not an object",
                "missing_data": {"source_url": response.final_url},
                "non_object_data": {"data": ["not", "an", "object"]},
            }[corruption]
        state.save_checkpoint(target_id, "record_observation", key, payload)

        # Changing just the observation leaves the response and valid delivery rows intact.
        blocked = build_quality_report(config, state, current_id)
        assert blocked["semantic_drift"]["status"] == "incremental_coverage_incomplete"
        assert not notifiable_drift(blocked)
        if target == "baseline":
            assert blocked["semantic_drift"]["baseline_run_id"] == baseline_id

        state.save_record_observation(target_id, response, records)
        recovered = build_quality_report(config, state, current_id)
        assert recovered["semantic_drift"] == original["semantic_drift"]


def test_corrupt_observation_cannot_fall_back_even_when_all_responses_changed(tmp_path: Path) -> None:
    config = AppConfig(
        tmp_path / "task.yaml", tmp_path,
        {"project": {"name": "drift"}, "extract": {"fields": {"amount": {"type": "number"}}}},
        tmp_path,
    )
    with StateStore(tmp_path / "state.sqlite") as state:
        _run(state, config, 1)
        current_id, response, _ = _run(state, config, 100)
        state.conn.execute("UPDATE responses SET changed=1 WHERE run_id=?", (current_id,))
        key = response.request.fingerprint
        state.save_checkpoint(current_id, "record_observation", key, {"records": {}})
        report = build_quality_report(config, state, current_id)
        assert report["semantic_drift"]["status"] == "incremental_coverage_incomplete"
        assert not notifiable_drift(report)

        # A missing checkpoint still has the legacy delivery fallback, unlike
        # a present but corrupt checkpoint.
        with state.conn:
            state.conn.execute(
                "DELETE FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' AND idempotency_key=?",
                (current_id, key),
            )
        fallback = build_quality_report(config, state, current_id)
        assert fallback["semantic_drift"]["status"] == "compared"
        assert fallback["semantic_drift"]["comparison_population"]["current"] == "delivery_records"


@pytest.mark.parametrize("target", ["current", "baseline"])
def test_present_non_succeeded_observation_blocks_drift_even_with_valid_rows(
    tmp_path: Path, target: str,
) -> None:
    config = AppConfig(
        tmp_path / "task.yaml", tmp_path,
        {"project": {"name": "drift"}, "extract": {"fields": {"amount": {"type": "number"}}}},
        tmp_path,
    )
    with StateStore(tmp_path / "state.sqlite") as state:
        baseline = _run(state, config, 1)
        current = _run(state, config, 100)
        selected, response, _ = current if target == "current" else baseline
        key = response.request.fingerprint
        checkpoint = state.checkpoint(selected, "record_observation", key)
        assert checkpoint is not None
        with state.conn:
            state.conn.execute("UPDATE responses SET changed=1 WHERE run_id=?", (selected,))

        def report() -> dict:
            generated = build_quality_report(config, state, current[0])
            return json.loads(Path(generated["files"]["json"]).read_text(encoding="utf-8"))

        original = report()
        assert original["semantic_drift"]["comparison_population"][target] == "response_observations"
        assert [finding["kind"] for finding in notifiable_drift(original)] == ["magnitude"]
        for status in ("unverified", "failed"):
            state.save_checkpoint(selected, "record_observation", key, checkpoint["payload"], status=status)
            blocked = report()
            assert blocked["semantic_drift"]["status"] == "incremental_coverage_incomplete"
            assert not notifiable_drift(blocked)
            if target == "baseline":
                assert blocked["semantic_drift"]["baseline_run_id"] == baseline[0]

        # A genuinely absent checkpoint is different: all-changed delivery fallback remains valid.
        with state.conn:
            state.conn.execute(
                "DELETE FROM stage_checkpoints WHERE run_id=? AND stage='record_observation' AND idempotency_key=?",
                (selected, key),
            )
        fallback = report()
        assert fallback["semantic_drift"]["status"] == "compared"
        assert fallback["semantic_drift"]["comparison_population"][target] == "delivery_records"

        state.save_checkpoint(selected, "record_observation", key, checkpoint["payload"])
        assert report()["semantic_drift"] == original["semantic_drift"]
