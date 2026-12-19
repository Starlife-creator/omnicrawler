from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline


def test_cancelled_collection_keeps_the_last_verified_delivery(tmp_path: Path) -> None:
    task = tmp_path / "task.yaml"
    workspace = tmp_path / "work"
    db = workspace / "state.sqlite3"
    for name, row in (("first.json", 1), ("second.json", 2), ("third.json", 3)):
        (tmp_path / name).write_text(json.dumps([{"id": row}]), encoding="utf-8")
    raw: dict[str, Any] = {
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
    "inside_digest", "inside_generation", "inside_missing", "inside_invalid", "inside_large",
    "inside_freshness", "inside_checkpoint", "invalid_generation", "inside_stop_type", "inside_json",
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
    fired, turns, replacements, done, events, hooks = [], [], [], [], [], []  # type: ignore[var-annotated]

    def signal(where):
        if point == where and not fired:
            fired.append(where)
            if where in ("new_generation", "stale_generation", "inside_generation"):
                turns.append(control.reset())
            elif where == "inside_missing":
                control.path.unlink()
            elif where == "inside_stop_type":
                control.path.write_text(json.dumps({**control.read(), "stop_requested": 0}), encoding="utf-8")
            elif where == "inside_json":
                control.path.write_text("{", encoding="utf-8")
            elif where in {"inside_invalid", "invalid_generation"}:
                control.path.write_text('{"generation": 1, "stop_requested": false}', encoding="utf-8")
            elif where == "inside_large":
                control.path.write_text(json.dumps({**control.read(), "padding": " " * 8192}), encoding="utf-8")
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
        signal("invalid_generation")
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

        digest = pipe.state.export_input_digest

        def snapshot_digest(run):
            inside = pipe.state.conn.in_transaction
            result = digest(run)
            if inside:
                for case in ("inside_digest", "inside_generation", "inside_missing", "inside_invalid",
                             "inside_large", "inside_freshness", "inside_stop_type", "inside_json"):
                    signal(case)
                if point == "inside_freshness":
                    return "changed"
            return result

        if point == "inside_checkpoint":
            def after_receipt():
                signal("inside_checkpoint")
                return 1

            pipe.state.conn.create_function("after_receipt", 0, after_receipt)
            pipe.state.conn.execute("""
                CREATE TEMP TRIGGER late_delivery_stop AFTER INSERT ON stage_checkpoints
                WHEN NEW.stage='export_input' BEGIN SELECT after_receipt(); END
            """)
        monkeypatch.setattr(pipe.state, "export_input_digest", snapshot_digest)
        monkeypatch.setattr(pipe.state, "finish_export", accept)
        def should_stop():
            assert not pipe.state.conn.in_transaction
            return bool(fired) and point in ("predicate", "readback_predicate", "last_predicate", "new_generation")

        options = {"callback": callback, "on_progress": progress, "run_pdf": False, "should_stop": should_stop}
        errors = {"real_failure": (ValueError, "incomplete staged file"),
                  "rollback_error": (exporters._DeliveryRecoveryError, "回滚"),
                  "inside_freshness": (ValueError, "导出过程中记录"),
                  "inside_missing": (RuntimeError, "控制状态"),
                  "inside_stop_type": (RuntimeError, "控制状态"),
                  "inside_json": (RuntimeError, "控制状态"),
                  "invalid_generation": (RuntimeError, "控制状态"),
                  "inside_invalid": (RuntimeError, "控制状态"),
                  "inside_large": (RuntimeError, "控制状态"),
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
    elif point in ("receipts", "last_replace", "last_predicate") or point.startswith("inside_"):
        assert len(replacements) > 1
    else:
        assert not replacements
    if point in ("new_generation", "stale_generation", "inside_generation"):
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
    expected = ("", {})  # type: ignore[var-annotated]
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


@pytest.mark.parametrize("mode", ["stop", "resume", "again", "last_stop", "source", "proof", "unknown", "timeout"])
def test_busy_control_waits_only_after_confirmed_receipt_rollback(tmp_path, monkeypatch, mode):
    from contextlib import ExitStack

    from omnicrawler.core.file_lock import file_lock
    from omnicrawler.pipeline import _exports, exporters
    from omnicrawler.runtime.run_control import DeliveryConflictError, RunControl

    cfg, source = _ordinary_task(tmp_path)
    control = RunControl(cfg.workspace)
    db = cfg.workspace / "state.sqlite3"
    with Pipeline(cfg) as before:
        first = before.run(run_pdf=False)
    old = {Path(p): Path(p).read_bytes() for p in first["export"]["files"].values()}
    prior = _stored_receipts(db, first["run_id"])
    source.write_bytes(b'[{"id":300}]')
    seals, captures, writes, rollbacks, hooks = [], [], [], [], []  # type: ignore[var-annotated]
    with ExitStack() as held, Pipeline(cfg) as pipe:
        state = pipe.state
        pipe.registry.register_hook("before_export", lambda **_kw: hooks.append("before"))
        pipe.registry.register_hook("after_export", lambda **_kw: hooks.append("after"))
        digest, commit = state.export_input_digest, state.export_commit
        write, capture = exporters._publish_delivery, _exports.capture_export_receipts

        def collide(run):
            inside = state.conn.in_transaction
            snapshot = digest(run)
            if inside:
                if not seals or mode in {"again", "last_stop"}:
                    held.enter_context(file_lock(control.path.with_suffix(".lock"), timeout=0))
                seals.append(run)
            return snapshot

        def inspect(key):
            if seals and len(rollbacks) < len(seals):
                assert not state.conn.in_transaction
                with closing(sqlite3.connect(db, timeout=0)) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    assert writer.execute("SELECT status FROM export_commits WHERE idempotency_key=?", (key,)).fetchone() == ("running",)
                    writer.rollback()
                rollbacks.append(key)
                if mode == "timeout":
                    return commit(key)
                held.close()
                if mode == "unknown":
                    raise sqlite3.OperationalError("cannot reconcile")
                if mode == "stop" or (mode == "last_stop" and len(rollbacks) == 2):
                    control.request_stop()
                elif mode == "source" and len(rollbacks) == 1:
                    row, = state.rows("SELECT record_id FROM records WHERE run_id=?", (seals[-1],))
                    state.edit_record(row["record_id"], "id", 301)
                else:
                    control.pause()
                    control.resume()
            return commit(key)

        def watch(*args, **kwargs):
            writes.append(1)
            return write(*args, **kwargs)

        def proof(*args, **kwargs):
            assert not state.conn.in_transaction
            result = capture(*args, **kwargs)
            captures.append(result)
            return {} if mode == "proof" and len(captures) == 2 else result

        monkeypatch.setattr(state, "export_input_digest", collide)
        monkeypatch.setattr(state, "export_commit", inspect)
        monkeypatch.setattr(exporters, "_publish_delivery", watch)
        monkeypatch.setattr(_exports, "capture_export_receipts", proof)
        errors = {"again": (DeliveryConflictError, "控制正在切换"), "timeout": (DeliveryConflictError, "控制正在切换"),
                  "proof": (ValueError, "交付产物已变化"),
                  "source": (ValueError, "导出过程中记录"), "unknown": (RuntimeError, "回执状态无法确认")}
        if mode in errors:
            error, message = errors[mode]
            with pytest.raises(error, match=message):
                pipe.run(run_pdf=False)
            assert state.latest_run()["status"] == "failed"
        else:
            result = pipe.run(run_pdf=False)
            assert result["status"] == ("cancelled" if mode in {"stop", "last_stop"} else "succeeded")
        assert hooks == (["before", "after"] if mode == "resume" else ["before"])
        assert len(writes) == 1 and len(rollbacks) == (2 if mode in {"again", "source", "last_stop"} else 1)
        assert len(seals) == (1 if mode in {"stop", "unknown", "proof", "timeout"} else 2)
        assert len(captures) == (1 if mode in {"stop", "unknown", "timeout"} else 2)
        status = state.export_receipt_status(rollbacks[0])
        assert status == {"resume": "succeeded", "unknown": "running"}.get(mode, "failed")
        assert not state.conn.in_transaction
        assert state.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 60000
        if mode == "unknown":
            backup, = (cfg.workspace / "output").glob(".delivery-*/.rollback")
            assert all((backup / path.name).read_bytes() == data for path, data in old.items())
        elif mode != "resume":
            assert all(p.read_bytes() == data for p, data in old.items())
        assert _stored_receipts(db, first["run_id"]) == prior


@pytest.mark.parametrize("lost", ["none", "ack", "unlock"])
def test_control_lock_brackets_actual_sqlite_commit(tmp_path, monkeypatch, lost):
    from contextlib import contextmanager

    from omnicrawler.core.file_lock import FileLockBusyError, file_lock
    from omnicrawler.runtime import run_control
    from omnicrawler.runtime.run_control import RunControl

    cfg, _ = _ordinary_task(tmp_path)
    control = RunControl(cfg.workspace)
    observed = []
    with Pipeline(cfg) as pipe:
        state = pipe.state
        conn = state.conn
        finish = state.finish_export
        leave = type(conn).__exit__
        key = None

        def observe():
            with pytest.raises(FileLockBusyError), file_lock(control.path.with_suffix(".lock"), timeout=0):
                pytest.fail("control writer entered while committing")
            with closing(sqlite3.connect(state.path, timeout=0)) as other:
                status, = other.execute("SELECT status FROM export_commits WHERE idempotency_key=?", (key,)).fetchone()
            observed.append((conn.in_transaction, conn.execute("PRAGMA busy_timeout").fetchone()[0], status))

        def trace(db, *args):
            if db is not conn or not key:
                return leave(db, *args)
            observe()
            result = leave(db, *args)
            observe()
            return result

        def at_commit(name, *args, **kwargs):
            nonlocal key
            key = name
            try:
                finish(name, *args, **kwargs)
            finally:
                key = None
            control.request_stop()
            if lost == "ack":
                raise OSError("lost commit response")

        @contextmanager
        def unlock(*args, **kwargs):
            with file_lock(*args, **kwargs):
                yield
            if lost == "unlock" and key and kwargs.get("timeout") == 0:
                control.request_stop()
                raise FileLockBusyError("lost commit response")

        monkeypatch.setattr(run_control, "file_lock", unlock)
        conn.execute("PRAGMA busy_timeout=2171")
        monkeypatch.setattr(state, "finish_export", at_commit)
        monkeypatch.setattr(type(conn), "__exit__", trace)
        as_success = pipe.run(run_pdf=False)
        assert as_success["status"] == "succeeded"
        if lost != "none":
            # The durable commit is authoritative after a lost acknowledgement;
            # the run must stay succeeded and not be relabelled failed.
            summary = json.loads((cfg.workspace / "output/pipeline_summary.json").read_bytes())
            assert summary["export"]["run_id"] == state.latest_run()["run_id"]
        assert observed == [(True, 0, "running"), (False, 0, "succeeded")]
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 2171
        run_id = state.latest_run()["run_id"]
        assert state.latest_run()["status"] == "succeeded"
        assert len(state.rows("SELECT run_id FROM runs")) == 1
        assert len(state.rows("SELECT run_id FROM export_commits")) == 1
        from omnicrawler.services.verified_delivery import read_verified_delivery
        assert read_verified_delivery(cfg.workspace, run_id).placement == "published"
        assert state.export_receipt_status(f"{run_id}:export:default") == "succeeded"
        assert json.loads((cfg.workspace / "output/summary.json").read_bytes())["run_id"] == run_id


def test_live_receipt_never_commits_a_borrowed_transaction(tmp_path):
    from omnicrawler.runtime.run_control import DeliveryClaim, RunControl

    cfg, _ = _ordinary_task(tmp_path)
    with Pipeline(cfg) as pipe:
        state = pipe.state
        control = RunControl(cfg.workspace)
        claim = DeliveryClaim(control.path, control.reset()["generation"])
        state.conn.execute("BEGIN IMMEDIATE")
        state.conn.execute("CREATE TABLE outer_test(value INTEGER)")
        try:
            with pytest.raises(RuntimeError, match="外层事务"):
                state.finish_export("other", {}, delivery_claim=claim)
            assert state.conn.in_transaction
            with closing(sqlite3.connect(state.path, timeout=0)) as peer:
                assert peer.execute("SELECT name FROM sqlite_master WHERE name='outer_test'").fetchone() is None
        finally:
            state.conn.rollback()



@pytest.mark.parametrize("mode", ["confirmed", "stopped", "terminal_stop", "missing", "wrong_run", "display_partial"])
def test_retained_delivery_does_not_depend_on_legacy_run_summary(tmp_path, monkeypatch, mode):
    from omnicrawler.pipeline.delivery_cutoff import ConfirmedDelivery
    from omnicrawler.services.verified_delivery import (
        VerifiedDeliveryUnavailableError,
        read_verified_delivery,
    )

    cfg, source = _ordinary_task(tmp_path)
    cfg.section("outputs")["retain_verified_previous"] = True
    db, output = cfg.workspace / "state.sqlite3", cfg.workspace / "output"
    with Pipeline(cfg) as pipeline:
        a = pipeline.run(run_pdf=False)
    summary_file = output / "pipeline_summary.json"
    original = summary_file.read_bytes()
    prior = {Path(p).name: (Path(p).read_bytes(), Path(p).stat().st_mtime_ns) for p in a["export"]["files"].values()}
    source.write_bytes(b'[{"id":902}]')
    observed = []  # type: ignore[var-annotated]

    with Pipeline(cfg) as pipeline:
        matches_state = ConfirmedDelivery.matches_state

        def compare_snapshot(proof, state, run_id, generation):
            matched = matches_state(proof, state, run_id, generation)
            if mode == "terminal_stop" and state.conn.in_transaction:
                assert matched and state.latest_run()["status"] == "running"
                pipeline.run_control.request_stop()
            return matched

        def set_display_values(*, summary, **_):
            # An ordinary owner hook reuses a view ID or adds a UI-only partial qualifier.
            if mode == "wrong_run":
                summary["run_id"] = a["run_id"]
            elif mode == "display_partial":
                summary["status"] = "partial_success"

        def fail_summary(_summary):
            if not observed:
                run_id = pipeline.state.latest_run()["run_id"]
                assert run_id != a["run_id"]
                observed.append(run_id)
                assert all(len(rows) == 1 for rows in _stored_receipts(db, run_id))
                assert read_verified_delivery(cfg.workspace, a["run_id"]).placement == "prior_receipt_in_rollback"
                with pytest.raises(VerifiedDeliveryUnavailableError):
                    read_verified_delivery(cfg.workspace, run_id)
                if mode == "stopped":
                    pipeline.run_control.request_stop()
                elif mode == "missing":
                    (output / "records.csv").rename(tmp_path / "owned-postcommit-csv")
            raise PermissionError("owned legacy summary is held open")

        if mode in {"wrong_run", "display_partial"}:
            pipeline.registry.register_hook("after_run", set_display_values)
        monkeypatch.setattr(ConfirmedDelivery, "matches_state", compare_snapshot)
        monkeypatch.setattr(pipeline, "_write_pipeline_summary", fail_summary)
        if mode == "confirmed":
            b = pipeline.run(run_pdf=False)
            assert b["status"] == "succeeded" and b["pipeline_summary_status"] == "unavailable"
            assert "pipeline_summary" not in b
        else:
            with pytest.raises(PermissionError, match="legacy summary"):
                pipeline.run(run_pdf=False)
            assert pipeline.state.latest_run()["status"] != "succeeded"
        assert not pipeline.state.conn.in_transaction

    assert summary_file.read_bytes() == original
    run_id, = observed
    if mode == "confirmed":
        assert read_verified_delivery(cfg.workspace, run_id).records[0]["data"]["id"] == 902
        assert read_verified_delivery(cfg.workspace, run_id, fmt="csv").records_total == 1
        assert not list(output.glob(".delivery-*"))
    else:
        with pytest.raises(VerifiedDeliveryUnavailableError):
            read_verified_delivery(cfg.workspace, run_id)
        backup, = output.glob(".delivery-*/.rollback")
        assert all(((backup / n).read_bytes(), (backup / n).stat().st_mtime_ns) == bits for n, bits in prior.items())
        assert read_verified_delivery(cfg.workspace, a["run_id"]).records[0]["data"]["id"] == 100
