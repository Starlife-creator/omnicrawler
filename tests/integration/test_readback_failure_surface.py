"""Only an actual built-in readback rejection can annotate a failed run."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline, exporters
from omnicrawler.state import StateStore

_FILES = {"jsonl": "records.jsonl", "csv": "records.csv", "xlsx": "extraction_results.xlsx"}


def _task(root, *, enabled=True, excel=False, extra=False, artifact_report=False):
    path = root / "local.json"
    if excel:
        pytest.importorskip("openpyxl")
    outputs: dict[str, object] = {"jsonl": True, "csv": True, "xlsx": excel, "verify_jsonl": enabled,
                                  "verify_records_csv": enabled, "verify_records_xlsx": enabled and excel}
    if artifact_report:
        outputs["verify_artifact_report"] = True
    if extra:
        outputs.update(plugin_exporters=["fixture"], optional_plugin_exporters=["fixture"])
    path.write_text(json.dumps({
        "project": {"name": "receipts", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "egress": {"enabled": False},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"name": {"path": "name"}}},
        "outputs": outputs,
    }), encoding="utf-8")
    (root / "input.json").write_bytes(b'[{"name":"before"}]')
    return load_config(path)


def _status(config, capsys):
    from omnicrawler.cli import main

    capsys.readouterr()
    args = ["status", "-c", str(config.path)]
    main([*args, "--format", "text"])
    text = capsys.readouterr().out
    main([*args, "--json"])
    crawl = json.loads(capsys.readouterr().out)["crawl"]
    return text, crawl


@pytest.mark.parametrize("surface", ["jsonl", "csv", "xlsx"])
@pytest.mark.parametrize("extra", [False, True])
def test_failed_run_exposes_only_the_rejected_surface(tmp_path, monkeypatch, capsys, caplog, surface, extra):
    from omnicrawler.cli import main

    config = _task(tmp_path, excel=not extra or surface == "xlsx", extra=extra)
    with Pipeline(config) as pipeline:
        if extra:
            pipeline.registry.register_exporter("fixture", lambda *a: {"done": True})
        old = pipeline.run()
        assert old["status"] == "succeeded"
        if extra:
            assert old["export"]["delivery_outcome"]["exporters"]["default"] == {"required": True, "status": "succeeded"}
        else:
            assert "delivery_outcome" not in old["export"]
        key = old["run_id"] + ":export:default"
        receipt = pipeline.state.export_commit(key)
    before = {Path(p): (Path(p).read_bytes(), Path(p).stat().st_mtime_ns) for p in old["export"]["files"].values()}
    (tmp_path / "input.json").write_bytes(b'[{"name":"new"}]')
    original = exporters.build_quality_report

    def damage(*args, **kwargs):
        result = original(*args, **kwargs)
        stage = kwargs["output_dir"]
        assert stage.name.startswith(".delivery-")
        (stage / _FILES[surface]).write_bytes(b"PRIVATE-ROW-OR-PATH")
        return result

    monkeypatch.setattr(exporters, "build_quality_report", damage)
    if extra:
        with Pipeline(config) as pipeline:
            pipeline.registry.register_exporter("fixture", lambda *a: pytest.fail("supplement reached"))
            with pytest.raises(ValueError) as error:
                pipeline.run()
            assert type(error.value) is ValueError and _FILES[surface] in str(error.value)
    else:
        with pytest.raises(SystemExit) as exit_info:
            main(["run", "-c", str(config.path), "--json"])
        out, err = capsys.readouterr()
        report = json.loads(out)
        assert exit_info.value.code == 1 and not report["ok"]
        assert report["error"]["type"] == "ValueError" and _FILES[surface] in report["error"]["message"]
        assert "PRIVATE-ROW-OR-PATH" not in out + err

    data = json.loads((config.workspace / "output/pipeline_summary.json").read_text(encoding="utf-8"))
    assert data["status"] == "failed" and _FILES[surface] in data["error"]
    with StateStore(config.workspace / "state.sqlite3") as state:
        saved = state.latest_run()
        assert saved["run_id"] == data["run_id"] and saved["status"] == "failed"
        assert json.loads(saved["summary_json"])["export"] == data["export"]
        assert state.export_commit(key) == receipt
        failure = state.export_commit(data["run_id"] + ":export:default")
        assert failure["status"] == "failed"
        assert "PRIVATE-ROW-OR-PATH" not in str(failure) + str(saved) + str(data) + caplog.text
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == pair for p, pair in before.items())
    attempts = data["export"]["delivery_outcome"]["exporters"]
    if extra:
        assert attempts["fixture"] == {"status": "not_attempted", "required": False}
    assert attempts["default"] == {
        "required": True, "status": "failed", "reason": "invalid_input", "readback": surface,
    }
    text, crawl = _status(config, capsys)
    assert crawl["delivery"]["exporters"]["default"] == {
        "required": True, "at_run_end": "failed", "latest_receipt": "failed", "readback_at_run_end": surface,
    }
    assert f"运行结束时：{surface.upper()} 读回复核失败" in text and "--retry-exporter" not in text
    assert "PRIVATE-ROW-OR-PATH" not in text + str(crawl["delivery"])


def test_artifact_report_rejection_only_labels_the_report(tmp_path, monkeypatch, capsys, caplog):
    from omnicrawler.cli import main

    config = _task(tmp_path, enabled=False, artifact_report=True)
    with Pipeline(config) as pipeline:
        old = pipeline.run()
        assert old["status"] == "succeeded"
        assert old["export"]["artifact_integrity"]["total"] == 0
        assert old["export"]["delivery"]["artifact_report_readback"] == {"status": "matched", "scope": "report_only"}
        key = old["run_id"] + ":export:default"
        receipt = pipeline.state.export_commit(key)
    before = {Path(p): Path(p).read_bytes() for p in old["export"]["files"].values()}

    original = Path.open

    def report_read_failed(path, mode="r", *a, **kw):
        if path.name == "artifact_integrity.json" and path.parent.name.startswith(".delivery-") and "r" in mode:
            raise OSError("PRIVATE-READER-DETAIL")
        return original(path, mode, *a, **kw)

    with monkeypatch.context() as failing_read:
        failing_read.setattr(Path, "open", report_read_failed)
        with pytest.raises(SystemExit) as stopped:
            main(["run", "-c", str(config.path), "--json"])
        out, err = capsys.readouterr()

    report = json.loads(out)
    failure = report["error"]
    assert stopped.value.code == 1 and report["ok"] is False
    assert failure["type"] == "ValueError" and "artifact_integrity.json" in failure["message"]
    with StateStore(config.workspace / "state.sqlite3") as state:
        saved = state.latest_run()
        summary = json.loads(saved["summary_json"])
        assert saved["status"] == summary["status"] == "failed"
        assert saved["run_id"] == summary["run_id"]
        assert state.export_commit(key) == receipt
        failed_receipt = state.export_commit(saved["run_id"] + ":export:default")
        assert failed_receipt["status"] == "failed"
    assert summary["export"]["delivery_outcome"]["exporters"]["default"] == {
        "required": True, "status": "failed", "reason": "invalid_input", "readback": "artifact_report",
    }
    assert all(p.read_bytes() == data for p, data in before.items())

    text, crawl = _status(config, capsys)
    assert crawl["delivery"]["exporters"]["default"] == {
        "required": True, "at_run_end": "failed", "latest_receipt": "failed",
        "readback_at_run_end": "artifact_report",
    }
    assert "附件核验报告（仅报告） 读回复核失败" in text
    assert "PRIVATE-READER-DETAIL" not in out + err + text + str(crawl["delivery"]) + str(failed_receipt) + caplog.text

    def unrelated_failure(*a, **kw):
        raise ValueError(failure["message"])

    monkeypatch.setattr(exporters, "build_quality_report", unrelated_failure)
    with Pipeline(config) as pipeline:
        with pytest.raises(ValueError):
            pipeline.run()
        other = json.loads(pipeline.state.latest_run()["summary_json"])
    assert other["export"]["delivery_outcome"]["exporters"]["default"] == {
        "required": True, "status": "failed", "reason": "invalid_input",
    }


@pytest.mark.parametrize("enabled", [False, True])
def test_unrelated_failure_cannot_claim_readback_by_message_or_attributes(tmp_path, monkeypatch, capsys, enabled):
    config = _task(tmp_path, enabled=enabled)

    def fail(*a, **kw):
        exc = ValueError("records.csv 第 2 条（含表头）交付复核失败，未发布本次结果")
        vars(exc).update(readback="csv", _readback_surface="csv")
        raise exc

    monkeypatch.setattr(exporters, "build_quality_report", fail)
    with Pipeline(config) as pipeline:
        with pytest.raises(ValueError, match="records.csv"):
            pipeline.run()
        run = json.loads(pipeline.state.latest_run()["summary_json"])
    assert run["export"]["delivery_outcome"]["exporters"]["default"] == {
        "required": True, "status": "failed", "reason": "invalid_input",
    }
    text, crawl = _status(config, capsys)
    assert crawl["delivery"]["exporters"]["default"] == {
        "required": True, "at_run_end": "failed", "latest_receipt": "failed",
    }
    assert "读回复核失败" not in text


@pytest.mark.parametrize("nested", [False, True])
def test_supplement_cannot_claim_a_primary_readback(tmp_path, nested):
    config = _task(tmp_path, extra=True)

    def fail(*a, **kw):
        if nested:
            # Even a real check initiated by a supplement is not the primary's.
            from omnicrawler.pipeline.record_readback import verify_records_jsonl

            verify_records_jsonl(tmp_path / "missing", [], [], [], [], 1)
        exc = ValueError("records.csv PRIVATE-PLUGIN-DETAIL")
        vars(exc).update(readback="csv", _readback_surface="csv")
        raise exc

    with Pipeline(config) as pipeline:
        pipeline.registry.register_exporter("fixture", fail)
        result = pipeline.run()
    assert result["status"] == "partial_success" and "PRIVATE-PLUGIN-DETAIL" not in str(result)
    assert result["export"]["delivery_outcome"]["exporters"] == {
        "default": {"required": True, "status": "succeeded"},
        "fixture": {"required": False, "status": "failed", "reason": "invalid_input"},
    }

@pytest.mark.parametrize("where", ["publish", "supplement"])
def test_cannot_replay_an_earlier_readback_rejection(tmp_path, monkeypatch, where):
    first = _task(tmp_path)
    real = exporters.build_quality_report

    def damage(*a, **kw):
        report = real(*a, **kw)
        (kw["output_dir"] / "records.csv").write_bytes(b"bad")
        return report

    with monkeypatch.context() as broken, Pipeline(first) as pipeline:
        broken.setattr(exporters, "build_quality_report", damage)
        with pytest.raises(ValueError, match="records.csv") as prior:
            pipeline.run()
        earlier = json.loads(pipeline.state.latest_run()["summary_json"])
        assert earlier["export"]["delivery_outcome"]["exporters"]["default"]["readback"] == "csv"

    def reuse(*a, **kw):
        raise prior.value

    config = _task(tmp_path, extra=where == "supplement")
    with Pipeline(config) as pipeline:
        if where == "publish":
            monkeypatch.setattr(exporters, "_publish_delivery", reuse)
            with pytest.raises(ValueError) as current:
                pipeline.run()
            assert current.value is prior.value
        else:
            pipeline.registry.register_exporter("fixture", reuse)
            assert pipeline.run()["status"] == "partial_success"
        latest = json.loads(pipeline.state.latest_run()["summary_json"])
        attempts = latest["export"]["delivery_outcome"]["exporters"]
        assert all("readback" not in attempt for attempt in attempts.values())
        failed = attempts["default" if where == "publish" else "fixture"]
        assert failed["reason"] == "invalid_input" and failed["status"] == "failed"


def test_missing_excel_engine_is_not_failed_readback(tmp_path, monkeypatch):
    import sys

    config = _task(tmp_path, excel=True)
    monkeypatch.setitem(sys.modules, "openpyxl", None)
    with Pipeline(config) as pipeline:
        with pytest.raises(ValueError, match="openpyxl"):
            pipeline.run()
        summary = json.loads(pipeline.state.latest_run()["summary_json"])
    assert summary["export"]["delivery_outcome"]["exporters"]["default"] == {
        "required": True, "status": "failed", "reason": "invalid_input",
    }

def test_later_success_does_not_rewrite_the_run_end_readback(tmp_path, monkeypatch, capsys):
    config = _task(tmp_path)
    original = exporters.build_quality_report

    def damage(*a, **kw):
        report = original(*a, **kw)
        (kw["output_dir"] / "records.jsonl").write_bytes(b"bad")
        return report

    with Pipeline(config) as pipeline:
        with monkeypatch.context() as broken:
            broken.setattr(exporters, "build_quality_report", damage)
            with pytest.raises(ValueError, match="records.jsonl"):
                pipeline.run()
        saved = pipeline.state.latest_run()
        result = pipeline._run_exports(saved["run_id"], force=True)
        assert result["delivery"]["jsonl_readback"] == {"status": "matched", "records": 1}
        assert "delivery_outcome" not in result
    text, crawl = _status(config, capsys)
    assert crawl["latest_run"]["summary_json"] == saved["summary_json"]
    assert crawl["delivery"]["exporters"]["default"] == {
        "required": True, "at_run_end": "failed", "latest_receipt": "succeeded", "readback_at_run_end": "jsonl",
    }
    assert "运行结束时：JSONL 读回复核失败" in text and "最新回执 成功" in text and "--retry-exporter" not in text


@pytest.mark.parametrize("fault", [
    "broken", "unknown", "mixed", "object", "list", "legacy", "different-run", "not-failed",
    "unfinished", "wrong-summary", "wrong-outcome", "optional", "success", "wrong-reason", "retry",
    "publication", "custom-primary", "supplement", "foreign-detail",
])
def test_status_never_projects_untrusted_or_misplaced_history(tmp_path, capsys, fault):
    config = _task(tmp_path)
    with StateStore(config.workspace / "state.sqlite3") as state:
        run_id = state.start_run("receipts", str(config.path))
        attempt = {"required": fault != "optional", "status": "succeeded" if fault == "success" else "failed",
                   "reason": "exporter_failed" if fault == "wrong-reason" else "invalid_input",
                   "readback": {"unknown": "private-extra", "mixed": "csv\nprivate-extra",
                                "object": {"csv": "private-extra"}, "list": ["private-extra"]}.get(fault, "csv")}
        if fault == "foreign-detail":
            attempt["extension"] = "private-extra"
        if fault == "legacy":
            del attempt["readback"]
        name = "fixture" if fault in {"custom-primary", "supplement"} else "default"
        attempts = {name: attempt}
        if fault == "supplement":
            attempts["default"] = {"required": True, "status": "succeeded"}
        outcome: dict[str, object] = {"status": "partial_success" if fault == "wrong-outcome" else "failed",
                                      "primary": "fixture" if fault == "custom-primary" else "default", "exporters": attempts}
        if fault == "retry":
            outcome.update(scope="retry")
        if fault == "publication":
            outcome.update(publication={"status": "unknown"})
        data = {"run_id": "other" if fault == "different-run" else run_id,
                "status": "cancelled" if fault == "wrong-summary" else "failed", "export": {"delivery_outcome": outcome}}
        state.finish_run(run_id, "succeeded" if fault == "not-failed" else "failed", data)
        with state.conn:
            if fault == "broken":
                state.conn.execute("UPDATE runs SET summary_json=? WHERE run_id=?", ('{"readback":"private-extra"', run_id))
            if fault == "unfinished":
                state.conn.execute("UPDATE runs SET finished_at=NULL WHERE run_id=?", (run_id,))
        before = state.latest_run()["summary_json"]
    text, crawl = _status(config, capsys)
    assert crawl["latest_run"]["summary_json"] == before  # Existing raw history remains intact.
    projected = json.dumps(crawl.get("delivery"))
    assert "private-extra" not in text + projected
    assert "readback_at_run_end" not in projected and "读回复核失败" not in text
