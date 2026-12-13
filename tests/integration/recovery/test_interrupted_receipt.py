"""Synthetic exception placement; not a claim about OS interruption or hard crashes."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline import Pipeline, exporters
from omnicrawler.pipeline.export_receipts import export_receipts_match
from omnicrawler.runtime.run_control import RunControl


def _config(root: Path):
    source, config = root / "data.json", root / "task.json"
    source.write_bytes(b'[{"item": "old"}]')
    config.write_text(json.dumps({
        "project": {"name": "interrupted", "workspace": "ws", "root": "."},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"item": {"path": "item"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        "egress": {"enabled": False},
    }), encoding="utf-8")
    return load_config(config), source


@pytest.mark.parametrize("point", [
    "committed", "after_export", "completed", "finished", "missing", "wrong_data", "edited",
    "artifact", "artifact_edited", "generation", "new_run", "before", "setup_change", "edited_input", "proof_change", "read_error",
    "secondary", "summary_error", "owner_changed", "late_stop", "stats_owner", "stats_terminal", "cleanup",
])
def test_interrupt_reconciles_only_this_receipt(tmp_path, monkeypatch, point):
    config, source = _config(tmp_path)
    with Pipeline(config) as previous:
        old = previous.run(run_pdf=False)
    product = config.workspace / "output"
    control = RunControl(config.workspace)
    pipeline_summary = product / "pipeline_summary.json"
    source.write_bytes(b'[{"item":"new"}]')
    marker = KeyboardInterrupt("synthetic delivery interruption")
    secondary = KeyboardInterrupt("second interruption while verifying")
    saved, events = {}, []
    with Pipeline(config) as pipe:
        state = pipe.state
        close, finish = state.finish_run, state.finish_export
        artifact = config.workspace / "raw" / "example.txt"

        def attach(run_id, **_kw):
            artifact.parent.mkdir(parents=True, exist_ok=True)
            artifact.write_bytes(b"first")
            request = CrawlRequest(artifact.as_uri())
            state.save_artifact(run_id, FetchResult(request, request.url, 200, {}, artifact.read_bytes(), 0), artifact)

        if point in ("artifact", "artifact_edited"):
            pipe.registry.register_hook("before_export", attach)
        lookup = state.export_commit
        write_summary = pipe._write_pipeline_summary

        def write(data):
            if point == "summary_error":
                raise OSError("simulated summary write")
            return write_summary(data)

        def remember(run_id):
            saved["run_id"] = run_id
            saved["run"] = dict(state.latest_run())
            saved["summary"] = pipeline_summary.read_bytes()
            saved["control"] = control.path.read_bytes()

        def commit(key, result, **kw):
            run_id = key.removesuffix(":export:default")
            saved["key"] = key
            saved["run_id"] = run_id
            if point == "before":
                raise marker
            finish(key, result, **kw)
            saved["commit"] = lookup(key)
            if point == "late_stop":
                control.request_stop()
            if point == "edited_input":
                record, = state.rows("SELECT record_id FROM records WHERE run_id=?", (run_id,))
                state.edit_record(record["record_id"], "item", "edited")
            if point == "setup_change":
                data = state.checkpoint(run_id, "setup", "setup")["payload"]
                state.save_checkpoint(run_id, "setup", "setup", {**data, "control_generation": "0" * 32})
            if point in ("after_export", "finished", "completed", "proof_change", "cleanup"):
                return
            if point == "generation":
                control.reset()
            if point == "new_run":
                state.start_run("another", str(config.path))
            if point == "artifact_edited":
                assert artifact.read_bytes() == b"first"
                artifact.write_bytes(b"other")
            if point == "edited":
                (product / "records.jsonl").write_bytes(b"changed\n")
            remember(run_id)
            raise marker

        def complete(run_id, status, data):
            close(run_id, status, data)
            if point == "finished" and status == "succeeded":
                remember(run_id)
                raise marker

        def on_event(event, info):
            if event == "completed":
                events.append(event)
                if point == "completed":
                    remember(info["run_id"])
                    raise marker

        def after_export(**kw):
            events.append("after_export")
            if point == "proof_change":
                identity = kw["run_id"]
                proof = state.checkpoint(identity, "export_input", saved["key"])["payload"]
                state.save_checkpoint(identity, "export_input", saved["key"], {**proof, "fingerprint": "changed"})
                remember(identity)
                raise marker
            if point == "after_export":
                remember(kw["run_id"])
                raise marker

        def recheck(key):
            row = lookup(key)
            if saved.get("commit") and point in ("missing", "wrong_data", "secondary", "read_error", "owner_changed"):
                times = saved.get("checks", 0)
                saved["checks"] = times + 1
                if times:  # First lookup is the real lost-ack handoff; only the later evidence is changed.
                    if point == "secondary":
                        raise secondary
                    if point == "read_error":
                        raise sqlite3.OperationalError("simulated inaccessible receipt")
                    if point == "owner_changed":
                        control.reset()
                        saved["control"] = control.path.read_bytes()
                        return row
                    if point == "missing":
                        return None
                    return {**row, "result": {**row["result"], "run_id": old["run_id"]}}
            return row

        stats = state.stats
        cleanup = exporters._remove_delivery_stage

        def observed_stats(run_id=None):
            result = stats(run_id)
            if saved.get("commit") and not saved.get("changed") and point in ("stats_owner", "stats_terminal"):
                saved["changed"] = True
                if point == "stats_owner":
                    control.reset()
                else:
                    complete_run = {"run_id": run_id, "status": "succeeded", "export": saved["commit"]["result"]}
                    write_summary(complete_run)
                    close(run_id, "succeeded", complete_run)
                remember(run_id)
            return result

        def interrupt_cleanup(*args, **kwargs):
            cleanup(*args, **kwargs)
            if point == "cleanup" and "commit" in saved:
                remember(saved["run_id"])
                raise marker

        monkeypatch.setattr(exporters, "_remove_delivery_stage", interrupt_cleanup)
        monkeypatch.setattr(state, "stats", observed_stats)
        monkeypatch.setattr(pipe, "_write_pipeline_summary", write)
        monkeypatch.setattr(state, "finish_export", commit)
        monkeypatch.setattr(state, "finish_run", complete)
        monkeypatch.setattr(state, "export_commit", recheck)
        pipe.registry.register_hook("after_export", after_export)
        pipe.registry.register_hook("after_run", lambda **_kw: events.append("after_run"))
        with pytest.raises(KeyboardInterrupt) as raised:
            pipe.run(run_pdf=False, callback=on_event)
        if point == "secondary":
            assert raised.value is secondary and secondary.__context__ is marker
        else:
            assert raised.value is marker
        assert pipe.egress._task_disabled.is_set()
        key = saved["key"]
        run_id = key.removesuffix(":export:default")
        target, = state.rows("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if point == "before":
            assert target["status"] == "cancelled" and control.read()["stop_requested"]
            assert lookup(key)["status"] == "failed" and not events
            return
        assert saved["commit"] == lookup(key) and saved["commit"]["status"] == "succeeded"
        assert control.path.read_bytes() == saved["control"]
        check = state.checkpoint(run_id, "export_input", key)
        valid = export_receipts_match(config.workspace, saved["commit"]["result"], check["payload"]["output_receipts"])
        assert valid is (point != "edited")
        if point == "stats_terminal":
            assert saved["changed"] and target == saved["run"] and target["status"] == "succeeded"
            assert pipeline_summary.read_bytes() == saved["summary"]
            return
        if point in ("finished", "completed"):
            assert target == saved["run"] and target["status"] == "succeeded"
            assert pipeline_summary.read_bytes() == saved["summary"]
            assert events == ["after_export", "after_run"] + (["completed"] if point == "completed" else [])
            return
        assert events == (["after_export"] if point in ("after_export", "proof_change") else [])
        summary = json.loads(target["summary_json"])
        assert target["status"] == summary["status"] == "cancelled"
        details = summary["export"]
        assert details["run_id"] == run_id
        if point in ("generation", "new_run", "summary_error", "owner_changed", "stats_owner"):
            assert pipeline_summary.read_bytes() == saved["summary"]
        else:
            assert json.loads(pipeline_summary.read_bytes()) == summary
        if point == "summary_error":
            assert any("OSError" in note for note in raised.value.__notes__)
        if point in ("committed", "after_export", "summary_error", "late_stop", "cleanup", "artifact"):
            assert details["delivery_outcome"]["publication"] == {"status": "committed"}
            assert details["files"] == saved["commit"]["result"]["files"]
        else:
            assert details["delivery_outcome"]["publication"] == {"status": "unknown"}
            assert "files" not in details

@pytest.mark.parametrize("edited", [False, True])
def test_interrupt_visible_only_with_exact_verified_desktop_files(tmp_path, monkeypatch, edited):
    pytest.importorskip("PySide6")
    from omnicrawler.gui.delegates.result_delivery import _manifest
    from omnicrawler.gui.runner.run_summary import load_pipeline_summary

    config, source = _config(tmp_path)
    with Pipeline(config) as pipe:
        first = pipe.run(run_pdf=False)
        assert _manifest(config.workspace)[0] == first["run_id"]
        source.write_bytes(b'[{"item":"second"}]')
        finish = pipe.state.finish_export

        def lose_ack(key, result, **kwargs):
            finish(key, result, **kwargs)
            if edited:
                Path(result["files"]["csv"]).write_bytes(b"changed")
            raise KeyboardInterrupt

        monkeypatch.setattr(pipe.state, "finish_export", lose_ack)
        with pytest.raises(KeyboardInterrupt):
            pipe.run(run_pdf=False)
        run = pipe.state.latest_run()
        details = load_pipeline_summary(config.workspace)
        assert details == json.loads(run["summary_json"])
        assert details["status"] == "cancelled"
        if edited:
            assert _manifest(config.workspace) == ("", {})
            assert details["export"]["delivery_outcome"]["publication"]["status"] == "unknown"
        else:
            owner, files = _manifest(config.workspace)
            assert owner == run["run_id"] != first["run_id"]
            assert set(files) == {"csv", "jsonl"}
            assert json.loads(files["jsonl"].read_bytes())["data"] == {"item": "second"}
