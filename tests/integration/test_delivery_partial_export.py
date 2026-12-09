"""Run real local collection and record delivery. Only the failing extra is a test exporter."""
from __future__ import annotations

import csv
import hashlib
import json

import pytest

from omnicrawler.commands import run_task
from omnicrawler.core.config import load_config
from omnicrawler.core.export_policy import optional_exporters
from omnicrawler.gui.runner.run_summary import build_run_summary_card
from omnicrawler.pipeline import core
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


@pytest.fixture
def task(tmp_path, monkeypatch):
    taskfile = tmp_path / "fixture.yaml"
    data = tmp_path / "items.json"
    data.write_text(json.dumps([{"id": value, "title": value} for value in ("A", "B")]))
    config = {
        "project": {"name": "feed-receipts", "workspace": "work"},
        "source": {"kind": "file", "local_files": [data.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}, "title": {"path": "title"}}},
        "outputs": {"xlsx": False, "plugin_exporters": ["feed-test", "other-test"],
                    "optional_plugin_exporters": ["feed-test"]},
        "egress": {"enabled": False},
    }
    calls = []
    original = core.build_registry

    def registry(*args, **kwargs):
        reg = original(*args, **kwargs)

        def feed(cfg, state, run_id, options):
            calls.append(("feed", run_id))
            if not options.get("title"):
                raise ValueError("private fixture payload: a@example.invalid")
            values = state.rows("SELECT data_json FROM records WHERE run_id=? ORDER BY record_id", (run_id,))
            with (cfg.workspace / "one-feed.json").open("x", encoding="utf-8") as stream:
                json.dump([json.loads(row["data_json"])["id"] for row in values], stream)
            return {"count": len(values)}

        def other(cfg, state, run_id, options):
            calls.append(("other", run_id))
            return {"count": 2}

        reg.register_exporter("feed-test", feed)
        reg.register_exporter("other-test", other)
        return reg

    monkeypatch.setattr(core, "build_registry", registry)
    taskfile.write_text(json.dumps(config))
    return taskfile, config, calls


def test_two_real_deliveries_survive_optional_failure_and_targeted_retry(task, tmp_path):
    path, config, calls = task
    out = tmp_path / "work" / "output"
    result = run_task.execute(str(path), "run", strict=True)
    run_id = result["run_id"]
    assert result["status"] == "partial_success" and result["exit_code"] != 0
    assert result["records"] == 2
    assert calls == [("feed", run_id), ("other", run_id)]
    facts = result["export"]["delivery_outcome"]["exporters"]
    assert {k: v["status"] for k, v in facts.items()} == {
        "default": "succeeded", "feed-test": "failed", "other-test": "succeeded"}
    assert not facts["feed-test"]["required"]
    assert facts["feed-test"]["reason"] == "invalid_input"
    assert any("feed-test" in line and level == "warn" for line, level in build_run_summary_card(result))
    assert not (tmp_path / "work/one-feed.json").exists()
    assert "a@example.invalid" not in json.dumps(result)
    with (out / "records.csv").open(encoding="utf-8-sig", newline="") as src:
        assert {row["id"] for row in csv.DictReader(src)} == {"A", "B"}
    assert {json.loads(s)["data"]["id"] for s in (out / "records.jsonl").read_text().splitlines()} == {"A", "B"}
    stable = [out / name for name in ("records.csv", "records.jsonl", "pipeline_summary.json")]
    before = [hashlib.sha256(f.read_bytes()).hexdigest() for f in stable]
    config["outputs"]["exporter_options"] = {"feed-test": {"title": "Valid Feed"}}
    path.write_text(json.dumps(config))
    (tmp_path / "items.json").unlink()  # Any accidental re-crawl would fail.
    service = ApplicationService(path)
    repair = service.export(run_id, retry_exporter="feed-test")
    assert repair["delivery_outcome"]["scope"] == "retry"
    assert repair["plugin_exporters"] == {"feed-test": {"count": 2}}
    assert calls == [("feed", run_id), ("other", run_id), ("feed", run_id)]
    assert set(json.loads((tmp_path / "work/one-feed.json").read_text())) == {"A", "B"}
    assert [hashlib.sha256(f.read_bytes()).hexdigest() for f in stable] == before
    with pytest.raises(ValueError, match="先前失败"):
        service.export(run_id, retry_exporter="feed-test")
    with pytest.raises(ValueError, match="run-id"):
        service.export(retry_exporter="feed-test")
    with pytest.raises(ValueError, match="主交付"):
        service.export("absent", retry_exporter="feed-test")
    with pytest.raises(ValueError, match="附加导出器"):
        service.export(run_id, retry_exporter="default")
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        assert state.latest_run()["status"] == "partial_success"
        assert state.export_commit(f"{run_id}:export:feed-test")["status"] == "succeeded"


def test_required_failure_preserves_primary_evidence_and_stops_next_exporter(task, tmp_path):
    path, config, calls = task
    config["outputs"]["optional_plugin_exporters"] = []
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="private fixture"):
        ApplicationService(path).run()
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        saved = state.latest_run()
        assert saved["status"] == "failed"
        summary = json.loads(saved["summary_json"])
        assert {k: v["status"] for k, v in summary["export"]["delivery_outcome"]["exporters"].items()} == {
            "default": "succeeded", "feed-test": "failed", "other-test": "not_attempted"}
        assert "files" in summary["export"]
        assert calls == [("feed", saved["run_id"])]


def test_previous_receipt_survives_failed_forced_export(task, tmp_path):
    path, config, _ = task
    config["outputs"]["exporter_options"] = {"feed-test": {"title": "ok"}}
    path.write_text(json.dumps(config))
    service = ApplicationService(path)
    result = service.run()
    assert result["status"] == "succeeded"
    run_id = result["run_id"]
    intended = tmp_path / "work/one-feed.json"
    good = intended.read_bytes()
    failed = service.export(run_id)  # A full refresh encounters the existing no-overwrite file.
    assert failed["delivery_outcome"]["status"] == "partial_success"
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        latest = state.export_commit(f"{run_id}:export:feed-test")
        assert latest["status"] == "failed" and latest["previous_success"] == {"count": 2}
    assert intended.read_bytes() == good


@pytest.mark.parametrize("value", ["feed", [None], ["other"], ["default"]])
def test_malformed_policy_cannot_downgrade_primary_or_unknown(value):
    with pytest.raises(ValueError):
        optional_exporters({"plugin_exporters": ["feed"], "optional_plugin_exporters": value})


def test_stream_summary_matches_persisted_outcome(task, tmp_path):
    path, config, _ = task
    config["source"] = {"kind": "long_poll", "seeds": ["https://fixture.invalid/feed"], "max_messages": 1}
    path.write_text(json.dumps(config))
    with core.Pipeline(load_config(path)) as pipeline:
        # This test targets stream finalization; no remote server or network request.
        pipeline.source.seed = lambda: ()
        result = pipeline.run()
        assert result["status"] == "partial_success"
        saved = pipeline.state.latest_run()
        assert saved["status"] == "partial_success"
        assert json.loads(saved["summary_json"])["export"] == result["export"]


def test_single_retry_must_reapply_delivery_gate(task, monkeypatch, tmp_path):
    path, config, calls = task
    result = ApplicationService(path).run()
    run_id = result["run_id"]
    before = (tmp_path / "work/output/records.csv").read_bytes()
    register = core.build_registry

    def blocked(*args, **kwargs):
        reg = register(*args, **kwargs)
        reg.register_hook("before_export", lambda **context: {"delivery_validation": {"fatal": True}})
        return reg

    monkeypatch.setattr(core, "build_registry", blocked)
    config["outputs"]["exporter_options"] = {"feed-test": {"title": "valid"}}
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="阻断"):
        ApplicationService(path).export(run_id, retry_exporter="feed-test")
    assert calls == [("feed", run_id), ("other", run_id)]
    assert not (tmp_path / "work/one-feed.json").exists()
    assert (tmp_path / "work/output/records.csv").read_bytes() == before


def test_legacy_fail_open_also_reports_partial_and_reprocess_is_not_all_green(task):
    path, config, _ = task
    config["plugins"] = {"fail_open": True}
    config["outputs"]["optional_plugin_exporters"] = []
    path.write_text(json.dumps(config))
    result = ApplicationService(path).run()
    assert result["status"] == "partial_success"
    with core.Pipeline(load_config(path)) as pipeline:
        update = pipeline.reprocess_records(result["run_id"])
        assert update["status"] == "partial_success"
        assert not update["export_refreshed"] and update["has_errors"]
        assert update["export"]["delivery_outcome"]["exporters"]["feed-test"]["status"] == "failed"


@pytest.mark.parametrize(("mode", "run_status"), [("valid", "succeeded"), ("optional", "partial_success"),
                                                 ("required", "failed")])
def test_cli_status_distinguishes_original_export_from_current_receipt(task, tmp_path, capsys, mode, run_status):
    from omnicrawler.cli._main import main

    path, config, _ = task
    if mode == "valid":
        config["outputs"]["exporter_options"] = {"feed-test": {"title": "valid"}}
    if mode == "required":
        config["outputs"]["optional_plugin_exporters"] = []
    path.write_text(json.dumps(config))

    def cli(args):
        try:
            main(args)
        except SystemExit as exc:
            return exc.code, capsys.readouterr().out
        return 0, capsys.readouterr().out

    code, _ = cli(["run", "-c", str(path), "--strict", "--json"])
    assert code == (0 if mode == "valid" else 1)
    args = ["status", "-c", str(path)]
    code, text = cli([*args, "--format", "text"])
    assert code == 0
    assert "feed-test" in text and ("必需" if mode == "required" else "可选") in text
    code, raw = cli([*args, "--json"])
    assert code == 0
    status = json.loads(raw)["crawl"]
    run = status["latest_run"]
    assert run["status"] == run_status
    before = run["summary_json"]
    historical = json.loads(before)["export"]["delivery_outcome"]["exporters"]
    facts = status["delivery"]["exporters"]
    assert status["delivery"]["primary"] == "default"
    assert facts["default"] == {"required": True, "at_run_end": "succeeded", "latest_receipt": "succeeded"}
    target = "succeeded" if mode == "valid" else "failed"
    assert facts["feed-test"] == {"required": mode == "required", "at_run_end": target, "latest_receipt": target}
    assert historical["feed-test"]["status"] == target
    assert facts["other-test"]["latest_receipt"] == (None if mode == "required" else "succeeded")
    assert ("--retry-exporter" in text) == (mode != "valid")
    assert "a@example.invalid" not in text
    out = tmp_path / "work/output"
    with (out / "records.csv").open(encoding="utf-8-sig", newline="") as stream:
        assert {r["id"] for r in csv.DictReader(stream)} == {"A", "B"}
    assert {json.loads(line)["data"]["id"] for line in (out / "records.jsonl").read_text().splitlines()} == {"A", "B"}
    if mode == "valid":
        return
    (tmp_path / "items.json").unlink()  # A retry/status read must not recrawl or alter the primary files.
    hashes = [hashlib.sha256((out / name).read_bytes()).digest() for name in ("records.jsonl", "records.csv")]
    config["outputs"]["exporter_options"] = {"feed-test": {"title": "fixed"}}
    path.write_text(json.dumps(config))
    code, raw = cli(["export", "-c", str(path), "--run-id", run["run_id"], "--retry-exporter", "feed-test", "--json"])
    assert code == 0 and json.loads(raw)["delivery_outcome"]["scope"] == "retry"
    code, raw = cli([*args, "--json"])
    repaired = json.loads(raw)["crawl"]
    assert code == 0 and repaired["latest_run"]["status"] == run_status
    assert repaired["latest_run"]["summary_json"] == before
    assert repaired["delivery"]["exporters"]["feed-test"] == {
        "required": mode == "required", "at_run_end": "failed", "latest_receipt": "succeeded"}
    _, text = cli([*args, "--format", "text"])
    target_line, = [line for line in text.splitlines() if "feed-test" in line]
    assert "失败" in target_line and "成功" in target_line and "--retry-exporter" not in text
    assert [hashlib.sha256((out / name).read_bytes()).digest() for name in ("records.jsonl", "records.csv")] == hashes
