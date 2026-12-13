from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline


def test_cancelled_collection_keeps_the_last_verified_delivery(tmp_path: Path) -> None:
    task = tmp_path / "task.yaml"
    workspace = tmp_path / "work"
    db = workspace / "state.sqlite3"
    for name, row in (("first.json", 1), ("second.json", 2), ("third.json", 3)):
        (tmp_path / name).write_text(json.dumps([{"id": row}]), encoding="utf-8")
    raw = {
        "project": {"name": "demo", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["first.json"]},
        "crawl": {"max_pages": 10, "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }
    task.write_text(json.dumps(raw), encoding="utf-8")
    with Pipeline(load_config(task)) as pipeline:
        first = pipeline.run()
    assert first["status"] == "succeeded" and first["records"] == 1
    files = set(Path(v) for v in first["export"]["files"].values())
    assert {workspace / "output" / name for name in ("records.jsonl", "records.csv", "summary.json")} <= files
    untouched = {p: p.read_bytes() for p in files}
    raw["source"]["local_files"] = ["second.json", "third.json"]
    task.write_text(json.dumps(raw), encoding="utf-8")
    stopped = []
    with Pipeline(load_config(task)) as pipeline:
        def stop_after_first(event: str, info: dict) -> None:
            if event == "crawl_progress" and info["processed"] == 1:
                current = pipeline.state.latest_run()
                assert current is not None and current["run_id"] != first["run_id"]
                with closing(sqlite3.connect(db)) as conn:
                    assert conn.execute("SELECT count(*) FROM records WHERE run_id=?",
                                        (current["run_id"],)).fetchone()[0] == 1
                assert {p: p.read_bytes() for p in files} == untouched
                stopped.append(current["run_id"])
                pipeline.run_control.request_stop()

        cancelled = pipeline.run(callback=stop_after_first)
    assert stopped == [cancelled["run_id"]]
    assert cancelled["status"] == "cancelled"
    assert {p: p.read_bytes() for p in files} == untouched
    assert cancelled["export"]["delivery_outcome"] == {"status": "not_published", "reason": "cancelled"}
    assert not cancelled["export"].get("files")
    assert Path(cancelled["export"]["error_center"]["files"]["json"]).is_relative_to(workspace / "diagnostics")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM export_commits WHERE run_id=?",
                            (cancelled["run_id"],)).fetchone()[0] == 0


def _stored_receipts(db: Path, run_id: str):
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        return (
            conn.execute("SELECT * FROM export_commits WHERE run_id=?", (run_id,)).fetchall(),
            conn.execute("SELECT * FROM stage_checkpoints WHERE run_id=? AND stage='export_input'", (run_id,)).fetchall(),
        )


def _ordinary_task(tmp_path, *, require_readback=False):
    source = tmp_path / "items.json"
    task = tmp_path / "local.json"
    source.write_bytes(b'[{"id":100}]')
    task.write_text(json.dumps({
        "project": {"name": "ordinary", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False, "verify_jsonl": require_readback},
        "egress": {"enabled": False},
    }), encoding="utf-8")
    return load_config(task), source


@pytest.mark.parametrize("point", [
    "crawl", "predicate", "export_progress", "readback", "readback_predicate", "before_first_replace",
    "after_one_replace", "receipts", "new_generation", "late_success", "real_failure", "stale_generation",
    "last_replace", "last_predicate", "rollback_error", "no_control", "alias", "blank", "duplicates",
])
def test_ordinary_delivery_stop_boundaries(tmp_path: Path, monkeypatch, point):
    """A new run has accepted records, but only a completed handoff makes them the delivery."""
    from omnicrawler.pipeline import _exports, exporters
    from omnicrawler.runtime.run_control import RunControl

    require_readback = point in {"readback", "readback_predicate", "new_generation", "stale_generation", "real_failure"}
    cfg, source = _ordinary_task(tmp_path, require_readback=require_readback)
    if point == "alias":
        cfg.section("outputs")["exporter"] = " DEFAULT "
    elif point == "blank":
        cfg.section("outputs")["exporter"] = "  "
    elif point == "duplicates":
        cfg.section("outputs")["plugin_exporters"] = [" default ", "DEFAULT"]
    db, output = cfg.workspace / "state.sqlite3", cfg.workspace / "output"
    control = RunControl(cfg.workspace)
    with Pipeline(cfg) as prior:
        first = prior.run(run_pdf=False)
    proof = _stored_receipts(db, first["run_id"])
    assert all(len(v) == 1 for v in proof)
    previous = {Path(p): Path(p).read_bytes() for p in first["export"]["files"].values()}
    assert {output / f for f in ("records.jsonl", "records.csv", "summary.json")} <= previous.keys()
    source.write_bytes(b'[{"id":201},{"id":202}]')
    fired, turns, replacements, done, events, hooks = [], [], [], [], [], []

    def signal(where):
        if point == where and not fired:
            fired.append(where)
            if where in ("new_generation", "stale_generation"):
                turns.append(control.reset())
            elif where == "no_control":
                control.path.write_text("{}", encoding="utf-8")
            elif where not in ("predicate", "readback_predicate", "last_predicate"):
                control.request_stop()

    def progress(event):
        events.append(event.state)
        if event.stage == "export" and event.state == "running":
            signal("export_progress")

    def callback(event, payload):
        if event == "crawl":
            signal("crawl")
            signal("predicate")
        if event == "completed":
            done.append(payload["status"])

    verify = exporters.verify_records_jsonl
    publish = exporters._publish_delivery
    capture = _exports.capture_export_receipts
    replace = Path.replace

    def readback(*args, **kwargs):
        verify(*args, **kwargs)
        signal("readback")
        signal("readback_predicate")
        signal("new_generation")
        signal("stale_generation")
        if point == "real_failure":
            signal("real_failure")
            raise ValueError("incomplete staged file")

    def before(*args, **kwargs):
        signal("before_first_replace")
        signal("alias")
        signal("blank")
        signal("duplicates")
        signal("no_control")
        return publish(*args, **kwargs)

    def move(path, target):
        if point == "rollback_error" and path.parent.name == ".rollback":
            raise PermissionError("synthetic file in use")
        result = replace(path, target)
        if path.parent.name.startswith(".delivery-") and Path(target).parent == output:
            replacements.append(path.name)
            signal("after_one_replace")
            signal("rollback_error")
            if path.name == "summary.json":
                signal("last_replace")
                signal("last_predicate")
        return result

    def snapshot(*args, **kwargs):
        result = capture(*args, **kwargs)
        signal("receipts")
        return result

    monkeypatch.setattr(exporters, "verify_records_jsonl", readback)
    monkeypatch.setattr(exporters, "_publish_delivery", before)
    monkeypatch.setattr(_exports, "capture_export_receipts", snapshot)
    monkeypatch.setattr(Path, "replace", move)
    with Pipeline(cfg) as pipe:
        finish = pipe.state.finish_export
        pipe.registry.register_hook("after_export", lambda **_kw: hooks.append("after_export"))

        def accept(*args, **kwargs):
            finish(*args, **kwargs)
            signal("late_success")

        monkeypatch.setattr(pipe.state, "finish_export", accept)
        def should_stop():
            return bool(fired) and point in ("predicate", "readback_predicate", "last_predicate", "new_generation")

        options = {"callback": callback, "on_progress": progress, "run_pdf": False, "should_stop": should_stop}
        errors = {"real_failure": (ValueError, "incomplete staged file"),
                  "rollback_error": (exporters._DeliveryRecoveryError, "回滚"),
                  "no_control": (RuntimeError, "控制状态")}
        if point in errors:
            error, message = errors[point]
            with pytest.raises(error, match=message):
                pipe.run(**options)
            assert fired == [point] and pipe.state.latest_run()["status"] == "failed" and not done and not hooks
            if point == "rollback_error":
                backup, = output.glob(".delivery-*/.rollback")
                assert (backup / replacements[0]).read_bytes() == previous[output / replacements[0]]
            else:
                assert all(p.read_bytes() == expected for p, expected in previous.items())
            assert _stored_receipts(db, first["run_id"]) == proof
            return
        result = pipe.run(**options)
        assert fired == [point] and result["records"] == 2
        assert pipe.state.latest_run()["status"] == result["status"]
        assert result["run_id"] != first["run_id"] and done == [result["status"]]
    attempt, checkpoint = _stored_receipts(db, result["run_id"])
    assert not list(output.glob(".delivery-*"))
    if point == "late_success":
        assert result["status"] == "succeeded" and events[-1] == "finished" and attempt and checkpoint
        assert hooks == ["after_export"]
        assert {json.loads(line)["data"]["id"] for line in (output / "records.jsonl").read_bytes().splitlines()} == {201, 202}
        return
    assert result["status"] == "cancelled" and events[-1] == "cancelled"
    assert result["export"]["delivery_outcome"] == {"status": "not_published", "reason": "cancelled"}
    assert not result["export"].get("files") and not checkpoint and not hooks
    latest = json.loads((output / "pipeline_summary.json").read_bytes())
    assert latest["status"] == "cancelled" and latest["run_id"] == result["run_id"]
    assert latest["export"] == result["export"] and "files" not in latest["export"]
    assert _stored_receipts(db, first["run_id"]) == proof
    assert all(p.read_bytes() == expected for p, expected in previous.items())
    if point in ("crawl", "predicate", "export_progress"):
        assert not attempt
    else:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
            row, = conn.execute("SELECT status,result_json FROM export_commits WHERE run_id=?", (result["run_id"],))
            assert row[0] == "failed" and json.loads(row[1]) == {"error": "cancelled"}
    if point == "after_one_replace":
        assert len(replacements) == 1
    elif point in ("receipts", "last_replace", "last_predicate"):
        assert len(replacements) > 1
    else:
        assert not replacements
    if point in ("new_generation", "stale_generation"):
        assert turns == [control.read()] and not turns[0]["stop_requested"]


@pytest.mark.parametrize("with_previous", [False, True])
def test_cancelled_ordinary_run_exposes_only_the_verified_manifest(tmp_path, monkeypatch, with_previous):
    pytest.importorskip("PySide6")
    from contextvars import copy_context

    from omnicrawler.gui.delegates.result_delivery import _manifest
    from omnicrawler.gui.runner.run_summary import load_pipeline_summary
    from omnicrawler.pipeline import exporters
    from omnicrawler.pipeline.delivery_cutoff import DeliveryCutoff
    from omnicrawler.runtime.run_control import RunControl

    cfg, source = _ordinary_task(tmp_path)
    expected = ("", {})
    if with_previous:
        with Pipeline(cfg) as previous:
            good = previous.run(run_pdf=False)
            expected = (good["run_id"], {key: Path(good["export"]["files"][key]) for key in ("jsonl", "csv")})
    source.write_bytes(b'[{"id":300}]')
    saved = []
    publish = exporters._publish_delivery

    def stop(*args, **kwargs):
        saved.append(copy_context())
        RunControl(cfg.workspace).request_stop()
        return publish(*args, **kwargs)

    with Pipeline(cfg) as pipe:
        with monkeypatch.context() as patch:
            patch.setattr(exporters, "_publish_delivery", stop)
            result = pipe.run(run_pdf=False)
        summary = load_pipeline_summary(cfg.workspace)
        assert summary["run_id"] == result["run_id"] and summary["status"] == "cancelled"
        assert _manifest(cfg.workspace) == expected
        assert saved[0].run(DeliveryCutoff.for_run, pipe.state, result["run_id"]) is None
        if with_previous:
            # An explicit re-export of a successful run is not the stopped live call.
            refreshed = pipe._run_exports(good["run_id"], force=True)
            assert refreshed["run_id"] == good["run_id"] and _manifest(cfg.workspace) == expected
        else:
            assert not any((cfg.workspace / "output" / p).exists() for p in ("records.jsonl", "records.csv", "summary.json"))


def test_custom_default_is_not_the_builtin_receipt_route(tmp_path, monkeypatch):
    from omnicrawler.pipeline.delivery_cutoff import DeliveryCutoff
    from omnicrawler.pipeline.exporters import export_all

    cfg, _ = _ordinary_task(tmp_path)
    selected = []

    def substitute(config, state, run_id):
        selected.append(DeliveryCutoff.for_run(state, run_id))
        return export_all(config, state, run_id)

    with Pipeline(cfg) as pipe:
        monkeypatch.setitem(pipe.registry.exporters, "default", substitute)
        result = pipe.run(run_pdf=False)
    assert result["status"] == "succeeded" and selected == [None]
