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
