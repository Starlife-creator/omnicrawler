"""The default JSONL must agree with the approved data before anything is replaced."""
from __future__ import annotations

import json
from concurrent.futures import CancelledError
from contextlib import contextmanager
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.pipeline import Pipeline, exporters
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


def _task(root, *, jsonl=True, verify=True):
    work = root / "work"
    work.mkdir()
    task = root / "task.json"
    (root / "source.json").write_text("[]", encoding="utf-8")
    outputs = {"csv": True, "xlsx": False, "jsonl": jsonl}
    if verify is not None:
        outputs["verify_jsonl"] = verify
    task.write_text(json.dumps({
        "project": {"name": "records", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["source.json"]},
        "outputs": outputs,
    }), encoding="utf-8")
    with StateStore(work / "state.sqlite3") as state:
        first = state.start_run("records", "task.json")
        second = state.start_run("records", "task.json")
        empty = state.start_run("records", "task.json")
        with state.conn:
            for key, run in (("old", first), ("a", second), ("b", second)):
                data = {"code": "0007", "note": "one\ntwo 汉字", "amount": 1.0, "values": [True, None, -0.0]}
                state.conn.execute(
                    "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                    "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (key, run, "fp-" + key, "https://example.invalid/" + key, "item", json.dumps(data),
                     json.dumps({"note": {"reference": key}}), "2026-12-12"),
                )
    return ApplicationService(task), first, second, empty


def _after_close(monkeypatch, change):
    original = exporters.build_quality_report

    def edit(*args, **kwargs):
        report = original(*args, **kwargs)
        path = kwargs["output_dir"] / "records.jsonl"
        assert path.parent.name.startswith(".delivery-")
        change(path)
        return report

    monkeypatch.setattr(exporters, "build_quality_report", edit)


@pytest.mark.parametrize(("before", "after"), [
    ('"0007"', '"7"'),
    ('"amount": 1.0', '"amount": 1'),
    ("[true, null, -0.0]", "[1, null, -0.0]"),
    ("[true, null, -0.0]", '[true, "null", -0.0]'),
    ("[true, null, -0.0]", "[true, null, 0.0]"),
    ('"reference": "b"', '"reference": "a"'),
    ('"fp-b"', '"fp-a"'),
    ("example.invalid/b", "example.invalid/a"),
    ('"record_id": "b"', '"record_id": "a"'),
    ('"2026-12-12"', '"2026-12-11"'),
    ('"code": "0007"', '"code": "private-value", "code": "0007"'),
    ('"code": "0007"', '"code": "0007", "private-field": "private-value"'),
])
def test_parseable_wrong_last_record_is_not_published(tmp_path, monkeypatch, before, after):
    def change(path):
        first, second = path.read_text(encoding="utf-8").splitlines()
        assert second.count(before) == 1
        path.write_text(first + "\n" + second.replace(before, after) + "\n", encoding="utf-8")

    _reject_in_direct_export(tmp_path, monkeypatch, change, 2)


@pytest.mark.parametrize(("fault", "line"), [
    ("lost", 2), ("extra", 3), ("reversed", 1), ("invalid", 2), ("duplicate", 2), ("blank", 2), ("utf8", 1),
])
def test_incomplete_or_reordered_file_is_not_published(tmp_path, monkeypatch, fault, line):
    def change(path):
        first, second = path.read_bytes().splitlines(keepends=True)
        path.write_bytes({
            "lost": first, "extra": first + second + first, "reversed": second + first, "utf8": b"\xff" + first + second,
            "invalid": first + b'{"private-field": ', "duplicate": first * 2, "blank": first + b"\n" + second,
        }[fault])

    _reject_in_direct_export(tmp_path, monkeypatch, change, line)


def _reject_in_direct_export(tmp_path, monkeypatch, change, line):
    service, old, current, _ = _task(tmp_path)
    prior = service.export(old)
    original = {Path(p): Path(p).read_bytes() for p in prior["files"].values()}
    _after_close(monkeypatch, change)
    with pytest.raises(ValueError, match=rf"records\.jsonl.*第 {line} 行") as error:
        service.export(current)
    assert "private" not in str(error.value) and str(tmp_path) not in str(error.value)
    assert all(path.read_bytes() == data for path, data in original.items())
    assert not list((tmp_path / "work/output").glob(".delivery-*"))


@pytest.mark.parametrize("jsonl", [True, False])
def test_empty_or_disabled_delivery_never_checks_an_old_visible_file(tmp_path, jsonl):
    service, _, current, empty = _task(tmp_path, jsonl=jsonl, verify=jsonl)
    report = service.export(current)
    assert report["records"] == 2 and ("jsonl" in report["files"]) is jsonl
    if jsonl:
        assert report["delivery"]["jsonl_readback"] == {"status": "matched", "records": 2}
        rows = [json.loads(line) for line in Path(report["files"]["jsonl"]).read_bytes().splitlines()]
        assert rows[0]["data"]["note"] == "one\ntwo 汉字"
        assert rows[0]["data"]["values"] == [True, None, -0.0]
    zero = service.export(empty)
    assert zero["records"] == 0 and ("jsonl" in zero["files"]) is jsonl
    if jsonl:
        assert Path(zero["files"]["jsonl"]).read_bytes() == b""
        assert zero["delivery"]["jsonl_readback"] == {"status": "matched", "records": 0}
    else:
        assert "jsonl_readback" not in zero["delivery"]


@pytest.mark.parametrize("value", [None, False])
def test_readback_is_not_implicitly_enabled(tmp_path, monkeypatch, value):
    service, _, current, _ = _task(tmp_path, verify=value)
    config = load_config(service.config_path)
    if value is None:
        assert "verify_jsonl" not in config.section("outputs")
    original = Path.open

    def guard(path, mode="r", *args, **kwargs):
        if path.name == "records.jsonl" and path.parent.name.startswith(".delivery-"):
            assert "r" not in mode
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    report = service.export(current)
    assert "jsonl_readback" not in report["delivery"] and report["records"] == 2


@pytest.mark.parametrize("settings", [
    {"verify_jsonl": "true"}, {"verify_jsonl": 1}, {"verify_jsonl": None}, {"jsonl": False},
    {"jsonl": "yes"}, {"exporter": "another"},
])
def test_invalid_verification_contract_is_rejected(tmp_path, settings):
    service, *_ = _task(tmp_path)
    task = service.config_path
    raw = json.loads(task.read_text(encoding="utf-8"))
    raw["outputs"].update(settings)
    task.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ConfigParseError, match=r"outputs\.verify_jsonl"):
        load_config(task)


def test_mid_verification_cancel_keeps_every_old_file(tmp_path, monkeypatch):
    service, old, current, _ = _task(tmp_path)
    prior = service.export(old)
    original = {Path(p): Path(p).read_bytes() for p in prior["files"].values()}
    open_path = Path.open
    reads = []

    @contextmanager
    def interrupt(path):
        with open_path(path, "rb") as stream:
            class Reader:
                def readline(self, size):
                    assert 0 < size < 8192
                    reads.append(size)
                    if len(reads) == 2:
                        raise CancelledError
                    return stream.readline(size)

            yield Reader()

    def guarded(path, mode="r", *args, **kwargs):
        if mode == "rb" and path.name == "records.jsonl" and path.parent.name.startswith(".delivery-"):
            return interrupt(path)
        return open_path(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded)
    with pytest.raises(CancelledError):
        service.export(current)
    assert len(reads) == 2
    assert all(path.read_bytes() == data for path, data in original.items())
    assert not list((tmp_path / "work/output").glob(".delivery-*"))


def test_opt_in_refreshes_old_receipt_then_reuses_its_own(tmp_path, monkeypatch):
    service, _, current, _ = _task(tmp_path, verify=None)
    config = load_config(service.config_path)
    with Pipeline(config) as pipeline:
        old = pipeline._run_exports(current)
        assert "jsonl_readback" not in old["delivery"]
        original = Path(old["files"]["jsonl"]).read_bytes()
        config.section("outputs")["verify_jsonl"] = True
        assert not validate_config(config, strict=True)[0]
        seen = []
        _after_close(monkeypatch, lambda path: seen.append(path.read_bytes()))
        current_report = pipeline._run_exports(current)
        again = pipeline._run_exports(current)
        assert seen == [original]
        assert again["delivery"]["jsonl_readback"] == {"status": "matched", "records": 2}
        assert again["delivery"] == current_report["delivery"]


def test_readback_matches_the_approved_view_without_a_second_redaction(tmp_path, monkeypatch):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    service, _, current, _ = _task(tmp_path)
    task = service.config_path
    raw = json.loads(task.read_text(encoding="utf-8"))
    raw["outputs"]["privacy"] = {"rules": [{"path": ["code"], "action": "remove"}]}
    task.write_text(json.dumps(raw), encoding="utf-8")
    report = service.export(current)
    assert report["privacy"]["counts"] == {"field": 2}
    rows = [json.loads(line) for line in Path(report["files"]["jsonl"]).read_bytes().splitlines()]
    assert all("code" not in row["data"] for row in rows)
    assert report["delivery"]["jsonl_readback"]["records"] == 2
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        row, = state.rows("SELECT data_json FROM records WHERE record_id='a'")
        assert json.loads(row["data_json"])["code"] == "0007"
