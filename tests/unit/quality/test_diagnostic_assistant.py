"""Evidence-first diagnostic explanation and opt-in AI ordering."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from omnicrawler.core.config import load_config
from omnicrawler.quality.diagnostic_assistant import (
    explain_failure,
    failure_facts,
    write_failure_explanation,
)
from omnicrawler.state import StateStore


def _fixture(tmp_path: Path):
    path = tmp_path / "task.yaml"
    path.write_text(
        "project: {name: SameName, task_id: chosen, workspace: work}\n"
        "source: {kind: static_html, seeds: ['https://example.org/?token=SECRET_QUERY']}\n",
        encoding="utf-8",
    )
    config = load_config(path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("SameName", str(path), task_id="chosen")
        state.save_checkpoint(run, "fetch", "step:1", {
            "step_id": "fetch:1", "http_status": 200, "records": 0, "url": "https://example.org/?token=SECRET_QUERY",
        })
        state.save_checkpoint(run, "extract", "step:1", {
            "step_id": "extract:1", "records": 0, "collection_state": "confirmed_empty",
        })
        state.save_checkpoint(run, "extract", "step:2", {
            "step_id": "extract:2", "records": 0, "collection_state": "no_match",
            "extraction_diagnostic": {"reason": "no_candidate_blocks", "candidate_blocks": 2},
        })
        state.save_checkpoint(run, "export", "export", {"error": "SECRET_ERROR"}, status="failed")
        state.add_error(run, None, "export", PermissionError("C:\\Users\\Alice\\private.db"), retryable=False)
        state.finish_run(run, "failed", {"export": {"records": 2, "delivery": {"records_delivered": 1}}})
    return config, run


class _Provider:
    supports_json_schema = False

    def __init__(self, payload: dict | None = None, *, error: Exception | None = None):
        self.payload = payload
        self.error = error
        self.calls: list[list[dict[str, str]]] = []

    def generate(self, messages, **_kwargs):
        self.calls.append(messages)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(text=json.dumps(self.payload, ensure_ascii=False), provider="fixture", model="fixture-model")


def test_deterministic_explanation_uses_counted_facts_not_raw_errors(tmp_path: Path) -> None:
    config, run = _fixture(tmp_path)
    result = explain_failure(config, run_id=run)
    facts = failure_facts(config, run_id=run)
    assert result["mode"] == "deterministic" and result["ai"] is None
    assert result["primary_stage"] == "export"
    assert result["next_action"] == "check_export_destination"
    assert "无需重新抓取" in result["next_step"]
    assert facts["denominators"] == {"entities": 0, "attempts": 0, "delivered": 2}
    ids = {item["code"]: item["id"] for item in facts["findings"]}
    assert result["finding_ids"] == [ids["stage_export"], ids["extraction_counts"]]
    dumped = json.dumps(result, ensure_ascii=False)
    assert all(secret not in dumped for secret in ("SECRET_QUERY", "SECRET_ERROR", "Alice", "private.db"))
    extraction = next(item for item in facts["stages"] if item["stage"] == "extract")
    assert extraction["extraction_summary"]["confirmed_empty"] == 1
    assert extraction["extraction_summary"]["no_match"] == 1
    assert extraction["extraction_summary"]["no_match_reasons"] == {"no_candidate_blocks": 1}


def test_ai_can_sort_named_findings_without_inventing_numbers(tmp_path: Path) -> None:
    config, run = _fixture(tmp_path)
    facts = failure_facts(config, run_id=run)
    ids = {item["code"]: item["id"] for item in facts["findings"]}
    provider = _Provider({
        "summary": "导出阶段失败，共 1 次错误。实体 0 条，尝试 0 次，交付 2 条。",
        "finding_ids": [ids["stage_export"], ids["denominators"]],
    })
    result = explain_failure(config, run_id=run, provider=provider)
    assert result["mode"] == "ai" and result["ai"]["status"] == "used"
    assert result["finding_ids"] == [ids["stage_export"], ids["denominators"]]
    assert result["primary_stage"] == "export"
    assert provider.calls and "SECRET_QUERY" not in json.dumps(provider.calls, ensure_ascii=False)


def test_ai_uncited_number_is_rejected_and_deterministic_fallback_remains(tmp_path: Path) -> None:
    config, run = _fixture(tmp_path)
    facts = failure_facts(config, run_id=run)
    stage_id = next(item["id"] for item in facts["findings"] if item["code"] == "stage_export")
    provider = _Provider({"summary": "导出阶段共有 99 次错误。", "finding_ids": [stage_id]})
    result = explain_failure(config, run_id=run, provider=provider)
    assert result["mode"] == "deterministic"
    assert result["ai"]["status"] == "rejected" and result["ai"]["reason"] == "uncited_number"
    assert "99" not in result["summary"]


def test_ai_provider_failure_drops_raw_error_text(tmp_path: Path) -> None:
    config, run = _fixture(tmp_path)
    provider = _Provider(error=TimeoutError("SECRET endpoint and token"))
    result = explain_failure(config, run_id=run, provider=provider)
    assert result["mode"] == "deterministic"
    assert result["ai"] == {"status": "failed", "reason": "TimeoutError"}
    assert "SECRET" not in json.dumps(result, ensure_ascii=False)


def test_unknown_run_is_explicitly_unknown(tmp_path: Path) -> None:
    config, _run = _fixture(tmp_path)
    result = explain_failure(config, run_id="0" * 32)
    assert result["primary_stage"] is None
    assert result["facts"]["state"] == "not_started"
    assert "没有可核对的运行记录" in result["summary"]


def test_deterministic_explanation_does_not_open_any_socket(tmp_path: Path) -> None:
    config, run = _fixture(tmp_path)
    with mock.patch("socket.socket.connect", side_effect=AssertionError("network used")):
        result = explain_failure(config, run_id=run)
    assert result["mode"] == "deterministic"


def test_write_preview_matches_file(tmp_path: Path) -> None:
    config, run = _fixture(tmp_path)
    target = tmp_path / "note" / "explanation.json"
    preview = explain_failure(config, run_id=run)
    written = write_failure_explanation(config, target, run_id=run)
    assert written == preview
    assert json.loads(target.read_text(encoding="utf-8")) == preview
