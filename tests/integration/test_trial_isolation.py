"""Observe effects through real trials and formal runs, without external services."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

from omnicrawler import sdk
from omnicrawler.core.config import load_config
from omnicrawler.core.file_lock import FileLockBusyError, file_lock
from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan, diff_plans
from omnicrawler.pipeline_ops.task_ir import TaskIR
from omnicrawler.pipeline_ops.trial import trial_config
from omnicrawler.services.getting_started import create_starter, progress


def _write(path, config):
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")


def test_trial_has_no_delivery_or_external_side_effects(tmp_path, monkeypatch):
    task = create_starter(tmp_path)
    raw = yaml.safe_load(task.read_text(encoding="utf-8"))
    external = tmp_path / "production"
    raw["storage"] = {"objects": {"local_directory": str(external / "objects")},
                      "records": {"backends": [{"kind": "postgresql", "dsn": "not-a-connection"}]}}
    raw["audit"] = {"chain_path": str(external / "production-audit.jsonl")}
    raw["updates"] = {"enabled": True, "identity_fields": ["name"],
                      "notifications": {"enabled": True, "webhook_url": "https://example.org/webhook"}}
    raw["outputs"].update(plugin_exporters=["no-trial-exporter"])
    raw["extract"]["fields"]["name"]["required"] = True
    _write(task, raw)
    config = load_config(task)
    previous = config.workspace / "output" / "records.jsonl"
    previous.parent.mkdir(parents=True)
    previous.write_text("previous", encoding="utf-8")
    calls = []
    monkeypatch.setattr("omnicrawler.services.record_notifications.dispatch", lambda *a, **kw: calls.append("notify"))
    monkeypatch.setattr("omnicrawler.services.record_sinks.PostgreSQLRecordSink", lambda *a, **kw: calls.append("pg"))
    result = sdk.sample(task, pages=7)
    report = result["sample"]
    assert result["ok"] and report["accepted"] and report["decision"] == "matched", result
    assert report["limit"] == 1 and report["records"] == 3
    assert report["delivery_outcome"]["status"] == "not_published"
    assert any(row["price"] == 0 and row["in_stock"] is False for row in report["preview"])
    assert "苹果" not in Path(result["report"]).read_text(encoding="utf-8")
    assert not external.exists() and calls == []
    assert not (config.workspace / "state.sqlite3").exists()
    assert not list(config.workspace.glob(".trial-*"))
    assert previous.read_text(encoding="utf-8") == "previous"


def test_no_match_is_not_a_confirmation_and_local_input_is_rechecked(tmp_path):
    task = create_starter(tmp_path)
    raw = yaml.safe_load(task.read_text(encoding="utf-8"))
    data = task.parent / "items.json"
    original = data.read_bytes()
    assert sdk.sample(task)["ok"]
    data.write_text('{"items": []}', encoding="utf-8")
    with pytest.raises(ValueError, match="试跑计划不一致"):
        sdk.run(task, require_sample_match=True)
    trial = sdk.sample(task)
    assert trial["sample"]["decision"] == "no_match" and not trial["ok"]
    assert progress(load_config(task))["next_step"]["step"] == "trial"
    with pytest.raises(ValueError, match="试跑计划不一致"):
        sdk.run(task, require_sample_match=True)
    raw["data_quality"] = {"confirmed_empty_sha256": [hashlib.sha256(data.read_bytes()).hexdigest()]}
    _write(task, raw)
    trial = sdk.sample(task)
    assert trial["ok"] and trial["sample"]["decision"] == "confirmed_empty"
    data.write_bytes(original)
    assert sdk.sample(task)["sample"]["decision"] == "matched"
    result = sdk.run(task, require_sample_match=True)
    assert result["status"] == "succeeded" and result["execution"]["bound_to_trial"]
    assert result["records"] == 3


def test_required_column_cannot_be_empty_even_when_other_columns_match(tmp_path):
    task = create_starter(tmp_path)
    raw = yaml.safe_load(task.read_text(encoding="utf-8"))
    raw["extract"]["fields"]["absent"] = {"path": "missing_field", "required": True}
    _write(task, raw)
    result = sdk.sample(task)
    assert not result["ok"] and result["sample"]["decision"] == "missing_required", result
    with pytest.raises(ValueError, match="试跑计划不一致"):
        sdk.run(task, require_sample_match=True)


def test_trial_budget_never_expands_and_no_write_methods(tmp_path):
    task = create_starter(tmp_path)
    cfg = load_config(task)
    cfg.raw["egress"].update(maximum_requests=2, maximum_runtime_seconds=5, maximum_bytes=32)
    isolated = trial_config(cfg, tmp_path / "trial", 3)
    assert isolated.trial and not cfg.trial
    assert isolated.section("egress") == cfg.section("egress")
    assert isolated.section("crawl")["max_pages"] == 1
    for invalid in (0, True, -1, 1.2, 11):
        with pytest.raises(ValueError):
            trial_config(cfg, tmp_path / "trial", invalid)
    cfg.raw["source"].update(kind="rest", method="POST")
    with pytest.raises(ValueError, match="只读试跑"):
        trial_config(cfg, tmp_path / "trial", 1)
    with file_lock(cfg.workspace / ".trial.lock"), pytest.raises(FileLockBusyError):
        sdk.sample(task)


def test_plan_diff_includes_explicit_null_bool_and_goal_not_explanation(tmp_path):
    raw = load_config(create_starter(tmp_path)).raw
    raw["project"]["description"] = "只更新发生更正的标段"
    raw["extract"]["fields"]["price"]["required"] = False
    ir = TaskIR.from_config(raw)
    assert ir.goal["description"] == "只更新发生更正的标段"
    ir.goal["description"] = "仅核对原件"
    assert ir.to_config()["project"]["description"] == "仅核对原件"
    before = compile_task_plan(ir)
    ir.fields["price"].update(required=0, default=None)
    after = compile_task_plan(ir)
    changes = {item["path"]: item for item in diff_plans(before, after)}
    assert changes["config.extract.fields.price.required"]["before"] is False
    assert not changes["config.extract.fields.price.default"]["before_present"]
    assert changes["config.extract.fields.price.default"]["after_present"]
    assert before.plan_hash != after.plan_hash
    assert after.plan_hash == compile_task_plan(ir, available_capabilities=[]).plan_hash
