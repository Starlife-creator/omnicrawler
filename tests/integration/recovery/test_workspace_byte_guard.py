"""Hard resource failure must not turn a partial working set into a new delivery."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline


def _task(root: Path, interval: int = 0):
    path = root / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "bound", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["a.json", "b.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        "crawl": {"concurrency": 1, "max_requests": 4, "max_pages": 4},
        "resources": {"maximum_workspace_bytes": 4 * 1024 * 1024, "check_interval_seconds": interval},
        "egress": {"enabled": False},
    }), encoding="utf-8")
    for key in ("a", "b"):
        (root / f"{key}.json").write_text(json.dumps([{"id": key}]), encoding="utf-8")
    return load_config(path)


@pytest.mark.parametrize("point", ["sample", "between_samples", "last_page"])
def test_hard_stop_keeps_verified_files_and_pending_work(tmp_path, point, monkeypatch):
    cfg = _task(tmp_path, 0 if point == "sample" else 1800)
    with Pipeline(cfg) as host:
        prior = host.run()
        receipt_key = prior["run_id"] + ":export:default"
        receipt = host.state.export_commit(receipt_key)
    files = {Path(path): Path(path).read_bytes() for path in prior["export"]["files"].values()}
    assert receipt and len(files) >= 2
    # Both inputs change so normal cross-run content deduplication cannot
    # hide which response was committed before and after the interruption.
    for key in ("a", "b"):
        (tmp_path / f"{key}.json").write_text(json.dumps([{"id": f"new-{key}"}]), encoding="utf-8")
    pressure = cfg.workspace / "storage.bin"
    pressure.write_bytes(b".")
    completed = []

    def grow(event, details):
        if event == "crawl_progress" and details["processed"] == 1:
            with pressure.open("wb") as stream:
                stream.truncate(4 * 1024 * 1024)
        if event == "completed":
            completed.append(details["status"])

    with Pipeline(cfg) as host:
        with monkeypatch.context() as patch:
            patch.setattr(host, "_run_exports", lambda *a, **k: pytest.fail("started export"))
            patch.setattr("omnicrawler.pipeline._run.run_pdf_stage", lambda *a, **k: pytest.fail("entered PDF"))
            current = host.run(max_pages=1 if point == "last_page" else 4, callback=grow)
        rid = current["run_id"]
        assert current["status"] == "failed" and completed == ["failed"]
        assert current["export"] == {"delivery_outcome": {"status": "not_published", "reason": "resource_limit"}}
        assert host.state.export_commit(receipt_key) == receipt
        assert host.state.export_commit(rid + ":export:default") is None
        assert host.state.latest_run()["status"] == "failed"
        remaining = int(point != "between_samples")
        assert host.state.pending_count() == remaining
        assert current["processed"] + remaining == 2
        assert host.state.stats(rid)["errors"] == 1
        assert host.state.checkpoint(rid, "crawl", "crawl")["payload"]["processed"] == current["processed"]
        assert all(path.read_bytes() == data for path, data in files.items())
        assert not list((cfg.workspace / "output").glob(".delivery-*"))
    pressure.write_bytes(b"")
    with Pipeline(cfg) as host:
        recovered = host.run(resume=bool(remaining))
        assert recovered["status"] == "succeeded" and host.state.pending_count() == 0
        assert recovered["processed"] == (remaining or 2)
        assert host.state.export_receipt_status(recovered["run_id"] + ":export:default") == "succeeded"
        if remaining:
            records = host.state.conn.execute(
                "SELECT data_json FROM records WHERE run_id IN (?,?)", (rid, recovered["run_id"])
            )
            assert sorted(json.loads(row[0])["id"] for row in records) == ["new-a", "new-b"]
            # The resume delivery still describes just its own round.
            assert len(Path(recovered["export"]["files"]["jsonl"]).read_bytes().splitlines()) == 1


@pytest.mark.parametrize("prior", [False, True])
def test_resource_failure_and_previous_owner_are_distinct_in_desktop(tmp_path, prior):
    pytest.importorskip("PySide6")
    from omnicrawler.gui.delegates.result_delivery import _manifest
    from omnicrawler.gui.runner.run_summary import load_pipeline_summary

    cfg = _task(tmp_path)
    expected = ("", {})
    if prior:
        with Pipeline(cfg) as host:
            good = host.run()
            expected = (good["run_id"], {key: Path(good["export"]["files"][key]) for key in ("jsonl", "csv")})

    def grow(event, details):
        if event == "crawl_progress":
            with (cfg.workspace / "extra").open("wb") as out:
                out.truncate(4 * 1024 * 1024)

    with Pipeline(cfg) as host:
        current = host.run(callback=grow)
    latest = load_pipeline_summary(cfg.workspace)
    assert latest["status"] == "failed" and latest["run_id"] == current["run_id"]
    assert latest["export"]["delivery_outcome"]["reason"] == "resource_limit"
    assert _manifest(cfg.workspace) == expected


@pytest.mark.parametrize("kind", ["ordinary_failure", "partial", "cap"])
def test_non_resource_terminal_behavior_is_unchanged(tmp_path, kind):
    cfg = _task(tmp_path)
    if kind != "cap":
        (tmp_path / "a.json").write_bytes(b"{")
        if kind == "ordinary_failure":
            (tmp_path / "b.json").write_bytes(b"{")
    with Pipeline(cfg) as host:
        result = host.run(max_pages=1 if kind == "cap" else 4)
        expected = {"ordinary_failure": "failed", "partial": "partial_success", "cap": "succeeded"}
        assert result["status"] == expected[kind]
        assert result["export"]["files"]["jsonl"]
        assert host.state.export_receipt_status(result["run_id"] + ":export:default") == "succeeded"


@pytest.mark.parametrize("stop", [True, False])
def test_late_pressure_respects_an_already_requested_stop(tmp_path, stop):
    cfg = _task(tmp_path, 1800)
    with Pipeline(cfg) as host:
        def finish_fetch(event, details):
            if event == "crawl":
                with (cfg.workspace / "last").open("wb") as out:
                    out.truncate(4 * 1024 * 1024)
                if stop:
                    host.run_control.request_stop()

        result = host.run(callback=finish_fetch)
        reason = "cancelled" if stop else "resource_limit"
        assert result["status"] == ("cancelled" if stop else "failed")
        assert result["export"]["delivery_outcome"] == {"status": "not_published", "reason": reason}
        assert host.state.stats(result["run_id"])["errors"] == (0 if stop else 1)
        assert not (cfg.workspace / "output/records.csv").exists()


@pytest.mark.parametrize("setting", ["elapsed", "disk"])
@pytest.mark.parametrize("when", ["sample", "end_with_workspace_quota", "end_without_workspace_quota"])
def test_resource_checks_guard_other_limits_without_new_unconditional_scans(tmp_path, setting, when):
    cfg = _task(tmp_path)
    if when != "end_with_workspace_quota":
        cfg.section("resources")["maximum_workspace_bytes"] = 0
    with Pipeline(cfg) as host:
        # Change only the fixture's guard, not the clock or free space.
        def midway(event, details):
            if event == "crawl_progress":
                if setting == "elapsed":
                    host.resource_guard.maximum_runtime_seconds = 3600
                    host.resource_guard.started -= 3601
                else:
                    host.resource_guard.minimum_free_disk_bytes = 1 << 60

        result = host.run(max_pages=2 if when == "sample" else 1, callback=midway)
        if when == "end_without_workspace_quota":
            assert result["status"] == "succeeded" and result["export"]["files"]["jsonl"]
        else:
            assert result["status"] == "failed"
            assert result["export"]["delivery_outcome"]["reason"] == "resource_limit"
            assert not (cfg.workspace / "output/records.csv").exists()


def test_native_workspace_gate_before_replacing_staged_csv_jsonl(tmp_path, monkeypatch):
    """The contained writer may stage past the sample, but not publish past the admission check."""
    from omnicrawler.pipeline import exporters
    from omnicrawler.runtime.resources import ResourceGuard, _directory_size

    observed = []
    check = ResourceGuard.check
    publish = exporters._publish_delivery

    def observe_check(guard, *, force=False):
        result = check(guard, force=force)
        if force:
            observed.append(("guard", result["workspace_bytes"]))
        return result

    def observe_publish(final, stage, *args, **kwargs):
        observed.append(("publish", _directory_size(final.parent)))
        return publish(final, stage, *args, **kwargs)

    monkeypatch.setattr(ResourceGuard, "check", observe_check)
    monkeypatch.setattr(exporters, "_publish_delivery", observe_publish)

    def snapshots(path):
        return {file.name: (file.read_bytes(), file.stat().st_mtime_ns)
                for file in path.iterdir() if file.is_file()}

    def cycle(folder, cap, *, held=False):
        root = tmp_path / folder
        root.mkdir()
        config = root / "task.json"
        config.write_text(json.dumps({
            "project": {"name": "staged-cap", "workspace": "work", "task_id": "native-one"},
            "source": {"kind": "file", "local_files": ["input.json"]},
            "extract": {"mode": "json", "item_path": "$[*]", "fields": {
                "id": {"path": "id"}, "payload": {"path": "payload"},
            }},
            "outputs": {"jsonl": True, "csv": True, "xlsx": False},
            "updates": {"enabled": True, "revisit_completed": True, "notifications": {"enabled": False}},
            "plugins": {"paths": [], "enabled_market_plugins": []},
            "crawl": {"concurrency": 1, "max_requests": 1, "max_pages": 1},
            "resources": {"maximum_workspace_bytes": cap, "check_interval_seconds": 1800},
        }), encoding="utf-8")
        source = root / "input.json"
        source.write_text('[{"id":"A","payload":"prior"}]', encoding="utf-8")
        cfg = load_config(config)
        with Pipeline(cfg) as host:
            first = host.run()
            key_a = first["run_id"] + ":export:default"
            receipt_a = host.state.export_commit(key_a)
            assert first["status"] == "succeeded" and receipt_a["status"] == "succeeded"
        output = cfg.workspace / "output"
        before = snapshots(output)
        assert {"records.csv", "records.jsonl", "summary.json", "pipeline_summary.json"} <= before.keys()
        input_rows = [{"id": f"B-{k:02}", "payload": "x" * 4690 + str(k)} for k in range(24)]
        source.write_text(json.dumps(input_rows), encoding="utf-8")
        observed.clear()
        with Pipeline(cfg) as host:
            second = host.run()
            run_id = second["run_id"]
            key_b = run_id + ":export:default"
            stored = host.state.export_commit(key_b)
            row = host.state.latest_run()
            assert row["run_id"] == run_id and row["status"] == second["status"]
            assert host.state.stats(run_id)["records"] == len(input_rows)
            assert host.state.export_commit(key_a) == receipt_a
            if held:
                expected = {"status": "not_published", "reason": "resource_limit"}
                assert second["status"] == "failed" and second["failure_reason"] == "resource_limit"
                assert second["export"]["delivery_outcome"] == expected
                assert json.loads(row["summary_json"])["export"]["delivery_outcome"] == expected
                assert stored["status"] == "failed" and host.state.checkpoint(run_id, "export_input", key_b) is None
            else:
                assert second["status"] == "succeeded" and stored["status"] == "succeeded"
        assert not list(output.glob(".delivery-*"))
        guard, stage = observed[-2:]
        assert guard[0] == "guard" and stage[0] == "publish"
        if held:
            assert guard[1] < cap < stage[1]
            assert snapshots(output) == before
        else:
            assert (output / "records.jsonl").read_bytes() != before["records.jsonl"][0]
            assert len((output / "records.jsonl").read_bytes().splitlines()) == len(input_rows)
        return guard[1], stage[1]

    safe = 10_000_000
    checked, staged = cycle("cal", safe)
    assert 100_000 < staged - checked < 2_000_000 and staged < safe
    cycle("cap", (checked + staged) // 2, held=True)
    cycle("off", 0)
