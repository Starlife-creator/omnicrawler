"""CLI status --explain-run integration, including explicit --explain-ai opt-in."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from omnicrawler.cli._handlers import _run_status
from omnicrawler.cli._main import build_parser
from omnicrawler.core.config import load_config
from omnicrawler.quality.diagnostic_assistant import failure_facts
from omnicrawler.state import StateStore


def _fixture(tmp_path: Path):
    path = tmp_path / "task.yaml"
    path.write_text(
        "project: {name: cli-explain, task_id: cli-task, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/]}\n",
        encoding="utf-8",
    )
    config = load_config(path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("cli-explain", str(path), task_id="cli-task")
        state.save_checkpoint(run, "fetch", "step:1", {"step_id": "fetch:1", "http_status": 200})
        state.save_checkpoint(run, "extract", "step:1", {"step_id": "extract:1", "records": 0,
                                                  "collection_state": "confirmed_empty"})
        state.save_checkpoint(run, "extract", "step:2", {"step_id": "extract:2", "records": 0,
                                                  "collection_state": "no_match",
                                                  "extraction_diagnostic": {"reason": "no_candidate_blocks", "candidate_blocks": 2}})
        state.save_checkpoint(run, "export", "export", {"error": "SECRET"}, status="failed")
        state.finish_run(run, "failed", {"export": {"records": 2}})
    return path, run


class _Provider:
    supports_json_schema = False

    def generate(self, _messages, **_kwargs):
        return SimpleNamespace(text=json.dumps(self.payload), provider="fixture", model="fixture-model")

    def __init__(self, path: Path, run: str):
        facts = failure_facts(load_config(path), run_id=run)
        ids = {item["code"]: item["id"] for item in facts["findings"]}
        self.payload = {
            "summary": "导出阶段失败，共 1 次错误。提取步骤共 2 个，确认空列表 1 个，未匹配 1 个。实体 0 条，交付 2 条。",
            "finding_ids": [ids["stage_export"], ids["extraction_counts"], ids["denominators"]],
        }


def test_status_explain_run_returns_local_deterministic_json(tmp_path: Path, capsys) -> None:
    path, run = _fixture(tmp_path)
    args = build_parser().parse_args(["status", "-c", str(path), "--explain-run", run, "--json"])
    _run_status(args)
    payload = json.loads(capsys.readouterr().out)
    explanation = payload["failure_explanation"]
    assert explanation["mode"] == "deterministic"
    assert explanation["primary_stage"] == "export"
    assert explanation["next_action"] == "check_export_destination"
    assert explanation["ai"] is None


def test_status_explain_ai_only_calls_an_explicit_provider(tmp_path: Path, capsys, monkeypatch) -> None:
    path, run = _fixture(tmp_path)
    monkeypatch.setattr("omnicrawler.services.ai_providers.build_provider",
                        lambda *_args, **_kwargs: _Provider(path, run))
    args = build_parser().parse_args(["status", "-c", str(path), "--explain-run", run, "--explain-ai", "--json"])
    _run_status(args)
    payload = json.loads(capsys.readouterr().out)
    explanation = payload["failure_explanation"]
    assert explanation["mode"] == "ai" and explanation["ai"]["status"] == "used"
    assert explanation["primary_stage"] == "export"
    assert "无需重新抓取" in explanation["next_step"]
