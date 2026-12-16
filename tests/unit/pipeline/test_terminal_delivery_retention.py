"""Retain one owned rollback stage until a verified ordinary terminal handoff."""
from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path

import pytest

from omnicrawler.core.file_lock import FileLockBusyError
from omnicrawler.pipeline import exporters
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.verified_delivery import VerifiedDeliveryUnavailableError, read_verified_delivery
from omnicrawler.state import StateStore


def _task(root: Path, *, enabled: bool = True) -> tuple[ApplicationService, Path, Path, str]:
    path = root / "task.json"
    path.write_text(json.dumps({
        "project":{"name":"owned-k16-terminal","root":".","workspace":"work","task_id":"owned-k16"},
        "source":{"kind":"file","local_files":["fixture.json"]},
        "extract":{"mode":"json","item_path":"$[*]"},
        "ai":{"mode":"disabled"}, "egress":{"enabled":False},
        "updates":{"enabled":False,"notifications":{"enabled":False}},
        "plugins":{"paths":[],"enabled_market_plugins":[]},
        "outputs":{"jsonl":True,"csv":True,"xlsx":False,"verify_jsonl":True,"verify_records_csv":True,
                   "retain_verified_previous":enabled},
    }), encoding="utf-8")
    source, work = root / "fixture.json", root / "work"
    source.write_text('[{"amount":"29"}]',encoding="utf-8")
    service = ApplicationService(path)
    first = service.run()
    assert first["status"] == "succeeded"
    source.write_text('[{"amount":"31"}]',encoding="utf-8")
    return service, source, work, first["run_id"]


def _stages(work):
    return list((work / "output").glob(".delivery-*"))


def _amount(preview):
    rows = preview.records
    assert len(rows) == 1
    return rows[0]["data"]["amount"]


@pytest.mark.parametrize("outcome", ["good", "wrong-after-terminal", "busy-cleanup", "prior-unverified"])
def test_stage_release_waits_for_authoritative_terminal(tmp_path, monkeypatch, outcome):
    service, _, work, prior = _task(tmp_path)
    finish = StateStore.finish_run
    states = []
    if outcome == "prior-unverified":
        integrity = work / "output/artifact_integrity.json"
        integrity.write_bytes(integrity.read_bytes() + b" ")

    if outcome == "busy-cleanup":
        file_lock = exporters.file_lock

        @contextmanager
        def held(*args, **kwargs):
            if kwargs.get("timeout") == 0.0:
                raise FileLockBusyError("fixture busy at cleanup")
            with file_lock(*args, **kwargs):
                yield

        monkeypatch.setattr(exporters, "file_lock", held)

    def finish_checked(self, run_id, status, summary):
        if status != "succeeded":
            return finish(self, run_id, status, summary)
        states.append(run_id)
        if outcome != "prior-unverified":
            assert len(_stages(work)) == 1
            assert _amount(read_verified_delivery(work, prior)) == "29"
        else:
            assert not _stages(work)
        with pytest.raises(VerifiedDeliveryUnavailableError, match="没有已结束"):
            read_verified_delivery(work, run_id)
        finish(self, run_id, status, summary)
        if outcome == "wrong-after-terminal":
            target = work / "output/records.jsonl"
            old = target.read_bytes()
            assert b'"31"' in old
            target.write_bytes(old.replace(b'"31"', b'"71"'))

    monkeypatch.setattr(StateStore, "finish_run", finish_checked)
    current = service.run()
    assert current["status"] == "succeeded" and states == [current["run_id"]]
    if outcome in {"wrong-after-terminal", "busy-cleanup"}:
        assert len(_stages(work)) == 1
        assert _amount(read_verified_delivery(work, prior)) == "29"
    else:
        assert not _stages(work)
        with pytest.raises(VerifiedDeliveryUnavailableError):
            read_verified_delivery(work, prior)
    if outcome == "wrong-after-terminal":
        with pytest.raises(VerifiedDeliveryUnavailableError):
            read_verified_delivery(work, current["run_id"])
    else:
        assert _amount(read_verified_delivery(work, current["run_id"])) == "31"


@pytest.mark.parametrize("variant", ["not-bool", "nondefault", "stream", "bad-notice"])
def test_retention_rejects_unsupported_opt_in(tmp_path, variant):
    from omnicrawler.core.config import load_config
    from omnicrawler.core.errors import ConfigParseError

    task=tmp_path/"task.json"
    source = {"kind":"file", "local_files":["fixture.json"]}
    outputs = {"retain_verified_previous": True}
    if variant == "not-bool":
        outputs["retain_verified_previous"] = "yes"
    elif variant == "nondefault":
        outputs["exporter"] = "different"
    else:
        source = {"kind":"sse", "seeds":["https://example.invalid/feed"]}
    updates = {"notifications": []} if variant == "bad-notice" else {}
    task.write_text(json.dumps({
        "project": {"name":"invalid", "root":".", "workspace":"work"},
        "outputs": outputs, "source": source, "updates": updates,
    }), encoding="utf-8")
    match = r"updates.notifications必须是对象" if variant == "bad-notice" else "outputs.retain_verified_previous"
    with pytest.raises(ConfigParseError, match=match):
        load_config(task)


def test_later_run_never_releases_or_adopts_the_previous_runs_orphan(tmp_path, monkeypatch):
    service, source, work, original = _task(tmp_path)
    finish = StateStore.finish_run
    opening = []

    def damaged_handoff(self, run_id, status, summary):
        finish(self, run_id, status, summary)
        if not opening:
            target = work / "output/records.jsonl"
            target.write_bytes(target.read_bytes().replace(b'"31"', b'"71"'))
        opening.append(run_id)

    monkeypatch.setattr(StateStore, "finish_run", damaged_handoff)
    second = service.run()
    assert second["status"] == "succeeded"
    orphan, = _stages(work)
    a = read_verified_delivery(work, original)
    assert a.placement == "prior_receipt_in_rollback" and _amount(a) == "29"
    with pytest.raises(VerifiedDeliveryUnavailableError):
        read_verified_delivery(work, second["run_id"])

    source.write_text('[{"amount":"41"}]',encoding="utf-8")
    third = service.run()
    assert third["status"] == "succeeded"
    latest = read_verified_delivery(work, third["run_id"])
    assert latest.placement == "published" and _amount(latest) == "41"
    assert _stages(work) == [orphan]
    assert read_verified_delivery(work, original) == a
    with pytest.raises(VerifiedDeliveryUnavailableError):
        read_verified_delivery(work, second["run_id"])


def test_explicit_false_keeps_ordinary_cleanup_and_receipt_contract(tmp_path, monkeypatch):
    service, _, work, first = _task(tmp_path, enabled=False)
    finish = StateStore.finish_run
    called = []

    def checked(self, run_id, status, summary):
        if status == "succeeded":
            called.append(run_id)
            assert not _stages(work)
            with pytest.raises(VerifiedDeliveryUnavailableError):
                read_verified_delivery(work, first)
        return finish(self, run_id, status, summary)

    monkeypatch.setattr(StateStore, "finish_run", checked)
    later = service.run()
    assert called == [later["run_id"]] and _amount(read_verified_delivery(work, later["run_id"])) == "31"


@pytest.mark.parametrize("case", ["running", "retrying", "terminal", "no-proof", "not-opted-in"])
def test_recovery_preserves_only_complete_protected_unfinished_receipt(tmp_path, monkeypatch, case):
    from omnicrawler.core.config import load_config
    from omnicrawler.runtime.recovery import RecoveryCenter
    from omnicrawler.services.verified_delivery import PendingDeliveryCustodyError

    class ProcessCut(BaseException):
        """Simulate process loss without normal exception-path reconciliation."""

    service, _, work, original = _task(tmp_path, enabled=case != "not-opted-in")
    finish = StateStore.finish_run
    lookup = []

    def stop_before_ack(state, run_id, status, summary, **kwargs):
        if status != "succeeded":
            finish(state, run_id, status, summary, **kwargs)
            return
        lookup.append(run_id)
        if case == "terminal":
            finish(state, run_id, status, summary, **kwargs)
        raise ProcessCut

    with monkeypatch.context() as hooks:
        hooks.setattr(StateStore, "finish_run", stop_before_ack)
        with pytest.raises(ProcessCut):
            service.run()

    run_id, = lookup
    config = load_config(tmp_path / "task.json")
    center = RecoveryCenter(config)
    database = work / "state.sqlite3"
    output = work / "output"
    if case == "retrying":
        # Prepare the same persistent state an earlier recovery would have left.
        with StateStore(database) as state:
            assert state.recover_incomplete_runs() == [run_id]
    elif case == "no-proof":
        summary = output / "summary.json"
        summary.write_bytes(summary.read_bytes() + b" ")

    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.rglob("*") if p.is_file()}
    control = (work / "run_control.json").read_bytes()
    if case in {"running", "retrying"}:
        result = center.overview()
        assert result["recommended_action"] == "inspect_logs"
        assert result["action_previews"]["continue"]["available"] is False
        assert run_id in result["action_previews"]["continue"]["effect"]
        key = f"{run_id}:export:default"
        with StateStore(database) as state:
            old = state.latest_run(), state.export_commit(key), state.checkpoint(run_id, "export_input", key)
        for action in (center.continue_incomplete, lambda: service.run(resume=True), lambda: service.export(run_id)):
            with pytest.raises(PendingDeliveryCustodyError, match=run_id) as blocked:
                action()
            assert blocked.value.retryable is False
        with StateStore(database) as state:
            assert (state.latest_run(), state.export_commit(key), state.checkpoint(run_id, "export_input", key)) == old
            assert len(state.list_runs()) == 2
        assert (work / "run_control.json").read_bytes() == control
        assert _amount(read_verified_delivery(work, original)) == "29"
        with pytest.raises(VerifiedDeliveryUnavailableError):
            read_verified_delivery(work, run_id)
    else:
        result = center.continue_incomplete()
        if case == "terminal":
            assert result["recovered_runs"] == []
            assert _amount(read_verified_delivery(work, run_id)) == "31"
        else:
            assert result["recovered_runs"] == [run_id]
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.rglob("*") if p.is_file()} == before
