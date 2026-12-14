"""Observe effects through real trials and formal runs, without external services."""

from __future__ import annotations

import hashlib
import json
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


def test_candidate_receipts_compare_local_sources_without_reusing_the_previous_trial(tmp_path):
    first = create_starter(tmp_path)
    matched = sdk.sample(first, pages=1)
    old_report = Path(matched["report"]).read_bytes()
    old_acceptance = Path(matched["acceptance_reference"]).read_bytes()
    second = first.with_name("other.yaml")
    other = first.with_name("private-input.json")
    other.write_text('{"items":[],"note":"PRIVATE-CANDIDATE"}', encoding="utf-8")
    raw = yaml.safe_load(first.read_text(encoding="utf-8"))
    raw["source"].update(local_files=[other.name], seeds=[other.as_uri()])
    _write(second, raw)
    empty = sdk.sample(second, pages=1)
    assert matched["ok"] and not empty["ok"]
    assert matched["report"] == empty["report"] and matched["acceptance_reference"] == empty["acceptance_reference"]
    assert matched["plan_hash"] != empty["plan_hash"]
    assert json.loads(Path(empty["acceptance_reference"]).read_bytes())["decision"] == "no_match"
    with pytest.raises(ValueError, match="试跑计划不一致"):
        sdk.run(first, require_sample_match=True)

    history = Path(matched["candidate_history"])
    assert history == Path(empty["candidate_history"]) == load_config(first).workspace / "preflight_candidates.json"
    saved = history.read_bytes()
    receipts = json.loads(saved)["receipts"]
    assert receipts == [matched["candidate_receipt"], empty["candidate_receipt"]]
    assert [row["decision"] for row in receipts] == ["matched", "no_match"]
    assert [row["records"] for row in receipts] == [3, 0]
    assert [row["plan_hash"] for row in receipts] == [matched["plan_hash"], empty["plan_hash"]]
    for row, trial, report, proof in (
        (receipts[0], matched, old_report, old_acceptance),
        (receipts[1], empty, Path(empty["report"]).read_bytes(), Path(empty["acceptance_reference"]).read_bytes()),
    ):
        assert row["historical_reference_only"] is True and row["source_kind"] == "file"
        assert row["run_id"] == trial["sample"]["run_id"]
        assert row["limit"] == row["responses"] == row["processed"] == 1
        assert row["report_sha256"] == hashlib.sha256(report).hexdigest()
        assert row["acceptance_sha256"] == hashlib.sha256(proof).hexdigest()
        assert not {"samples", "versions", "url", "config_sha256", "preview", "quality", "summary"} & row.keys()
    assert all(text not in saved.decode("utf-8") for text in ("PRIVATE-CANDIDATE", "private-input", "苹果", "price", "file:"))

    # Even putting a historical green receipt in the fixed slot cannot validate the original plan.
    Path(matched["acceptance_reference"]).write_text(json.dumps(receipts[0]), encoding="utf-8")
    with pytest.raises(ValueError, match="试跑计划不一致"):
        sdk.run(first, require_sample_match=True)
    with pytest.raises(ValueError):
        sdk.sample(first, pages=0)
    assert json.loads(Path(matched["acceptance_reference"]).read_bytes()) == {"decision": "pending"}
    assert history.read_bytes() == saved
    with pytest.raises(ValueError, match="试跑计划不一致"):
        sdk.run(first, require_sample_match=True)


def test_candidate_receipts_keep_repeated_observations_separate_and_bounded(tmp_path):
    task = create_starter(tmp_path)
    trials = [sdk.sample(task, pages=1) for _ in range(17)]
    assert all(trial["ok"] for trial in trials)
    receipts = [trial["candidate_receipt"] for trial in trials]
    assert len({row["run_id"] for row in receipts}) == 17
    assert len({row["plan_hash"] for row in receipts}) == 1
    history = Path(trials[-1]["candidate_history"])
    assert json.loads(history.read_bytes())["receipts"] == receipts[-16:]
    assert not (history.parent / "state.sqlite3").exists()


def test_candidate_receipts_leave_damaged_or_unavailable_history_alone(tmp_path):
    task = create_starter(tmp_path)
    first = sdk.sample(task, pages=1)
    history = Path(first["candidate_history"])
    bad = json.loads(history.read_bytes())
    row = bad["receipts"][0]
    damaged = [json.dumps({**bad, "receipts": [{**row, **change}]}).encode() for change in (
        {"records": True}, {"responses": -1}, {"preview": "PRIVATE"}, {"decision": "PRIVATE"},
        {"historical_reference_only": False}, {"run_id": "PRIVATE"}, {"report_sha256": "PRIVATE"},
    )]
    for content in (b"{", b" " * 65537, *damaged):
        history.write_bytes(content)
        result = sdk.sample(task, pages=1)
        assert result["ok"] and result["candidate_history"] is None
        assert result["candidate_receipt"]["decision"] == "matched"
        assert history.read_bytes() == content and "PRIVATE" not in json.dumps(result["candidate_receipt"])
    assert sdk.run(task, require_sample_match=True)["status"] == "succeeded"


def test_gui_save_keeps_the_local_trial_bound_to_the_same_inputs(tmp_path, capsys):
    pytest.importorskip("ruamel.yaml")
    from omnicrawler.cli import main
    from omnicrawler.gui.core.config_serializer import load_yaml_versioned, save_yaml
    from omnicrawler.templates.capture import config_digest

    task = tmp_path / "configs" / "task.yaml"
    task.parent.mkdir()
    task.write_text("""
project: {name: local, task_id: stable-task, workspace: work/local}
source: {kind: file, local_files: [a.json, b.json]}
crawl: {max_pages: 2, concurrency: 1}
outputs: {jsonl: true, csv: false, xlsx: false}
extract: {mode: json, item_path: "$.items[*]", fields: {sku: {path: sku}, amount: {path: amount}}}
""", encoding="utf-8")
    for name, sku, amount in (("a.json", "Q1", 12), ("b.json", "Q2", 21)):
        (task.parent / name).write_text(json.dumps({"items": [{"sku": sku, "amount": amount}]}), encoding="utf-8")
    before = load_config(task)
    trial = sdk.sample(task, pages=2)
    assert trial["ok"] and trial["sample"]["processed"] == trial["sample"]["records"] == 2
    receipt_path = Path(trial["acceptance_reference"])
    receipt = receipt_path.read_bytes()
    plan = sdk.compile(task)["plan_hash"]
    assert json.loads(receipt)["plan_hash"] == plan

    model, original = load_yaml_versioned(task)
    saved = save_yaml(model, task, expected_sha256=original)
    reopened, current = load_yaml_versioned(task)
    assert saved == current and reopened.task_id == model.task_id == "stable-task"
    assert receipt_path.read_bytes() == receipt
    assert config_digest(load_config(task)) == config_digest(before)
    capsys.readouterr()
    main(["plan", "-c", str(task)])
    assert json.loads(capsys.readouterr().out)["plan_hash"] == sdk.compile(task)["plan_hash"] == plan
    run = sdk.run(task, require_sample_match=True)
    assert run["status"] == "succeeded" and run["execution"]["bound_to_trial"] and run["records"] == 2
    records = (before.workspace / "output" / "records.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(row) for row in records]
    assert sorted((row["data"]["sku"], row["data"]["amount"]) for row in rows) == [("Q1", 12), ("Q2", 21)]
    inputs = {path.as_uri(): hashlib.sha256(path.read_bytes()).hexdigest() for path in task.parent.glob("*.json")}
    assert len(rows) == len(inputs) == 2
    assert {row["request_fingerprint"]: inputs[row["source_url"]] for row in rows} == {
        sample["request_fingerprint"]: sample["content_sha256"] for sample in json.loads(receipt)["samples"]
    }

    # Matching plan and task identity do not authorize a replacement input.
    (task.parent / "b.json").write_text('{"items":[]}', encoding="utf-8")
    with pytest.raises(ValueError, match="试跑计划不一致"):
        sdk.run(task, require_sample_match=True)
