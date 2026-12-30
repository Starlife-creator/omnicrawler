"""The main CSV is checked as logical rows before old files are replaced."""
from __future__ import annotations

import csv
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


def _task(root: Path, *, verify=True, jsonl=True):
    path = root / "task.json"
    outputs = {"csv": True, "jsonl": jsonl, "xlsx": False, "verify_jsonl": jsonl}
    if verify is not None:
        outputs["verify_records_csv"] = verify
    path.write_text(json.dumps({
        "project": {"name": "csv", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "extract": {"mode": "json", "fields": {"date": {"path": "date"}, "code": {"path": "code"}}},
        "outputs": outputs,
    }), encoding="utf-8")
    (root / "input.json").write_bytes(b"[]")
    with StateStore(root / "work/state.sqlite3") as state:
        old, current, empty = (state.start_run("csv", str(path)) for _ in range(3))
        with state.conn:
            for key, rid in (("old", old), ("a", current), ("b", current)):
                data = {"code": "00071", "date": "2026-12-12", "amount": 10.50, "empty": None,
                        "lines": 'A,\r\n"B"\n汉字', "list": [False, None, "abc"], "score": -0.0,
                        "source_url": "local label", "address": {"city": key}, "tag": "@label"}
                if key == "b":
                    data.update({"address.city": "literal", "large": "x" * 33000})
                state.conn.execute(
                    "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                    "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (key, rid, "fp-" + key, "https://example.invalid/" + key, "sample",
                     json.dumps(data), "{}", "2026-12-12"),
                )
    return path, old, current, empty


def _read(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.reader(stream))


def _edit(monkeypatch, change):
    original = exporters.build_quality_report

    def after_close(*args, **kwargs):
        result = original(*args, **kwargs)
        path = kwargs["output_dir"] / "records.csv"
        assert path.parent.name.startswith(".delivery-")
        change(path)
        return result

    monkeypatch.setattr(exporters, "build_quality_report", after_close)


@pytest.mark.parametrize("route", ["direct", "receipt", "private"])
@pytest.mark.parametrize("fault,position", [
    ("columns", 1), ("missing", 3), ("extra", 4), ("reordered", 2), ("utf8", 3), ("open_quote", 3),
    ("record_id", 3), ("source_url", 3), ("date", 3), ("code", 3), ("amount", 3), ("empty", 3),
    ("lines", 3), ("data.address.city", 3), ("large", 3),
])
def test_wrong_staged_csv_never_replaces_prior_files(tmp_path, monkeypatch, fault, position, route):
    path, old, current, _ = _task(tmp_path)
    service = ApplicationService(path)
    with Pipeline(load_config(path)) as pipeline:
        prior = pipeline._run_exports(old)
        state = pipeline.state
        receipt = state.export_commit(f"{old}:export:default")
    before = {Path(p): Path(p).read_bytes() for p in prior["files"].values()}

    def damage(file):
        rows = _read(file)
        if fault == "columns":
            for row in rows:
                row[4], row[5] = row[5], row[4]
        elif fault == "missing":
            rows.pop()
        elif fault == "extra":
            rows.append(rows[-1])
        elif fault == "reordered":
            rows[1], rows[2] = rows[2], rows[1]
        elif fault in ("open_quote", "utf8"):
            file.write_bytes(file.read_bytes()[:-2] + (b'\xff' if fault == "utf8" else b',"private'))
            return
        else:
            rows[2][rows[0].index(fault)] = {"code": "71", "amount": "10.50", "empty": "null",
                                           "record_id": "a", "source_url": "https://example.invalid/a",
                                           "large": "x" * 32699}.get(fault, "private")
        with file.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows(rows)

    _edit(monkeypatch, damage)
    with pytest.raises(ValueError, match=rf"records\.csv.*第 {position} ") as error:
        if route == "direct":
            service.export(current)
        elif route == "receipt":
            with Pipeline(load_config(path)) as pipeline:
                pipeline._run_exports(current)
        else:
            destination = tmp_path / "work/output/delivery-attempts/required-isolated"
            destination.mkdir(parents=True)
            with StateStore(tmp_path / "work/state.sqlite3") as opened:
                exporters._observed_export(load_config(path), opened, current, destination=destination)
    assert "private" not in str(error.value) and str(tmp_path) not in str(error.value)
    assert all(p.read_bytes() == data for p, data in before.items())
    with StateStore(tmp_path / "work/state.sqlite3") as opened:
        assert opened.export_commit(f"{old}:export:default") == receipt
        if route == "receipt":
            assert opened.export_receipt_status(f"{current}:export:default") == "failed"
    assert not list((tmp_path / "work/output").rglob(".delivery-*"))
    assert not list((tmp_path / "work/output").rglob("required-*/records.csv"))


@pytest.mark.parametrize("jsonl", [True, False])
def test_csv_text_contract_is_independent_of_jsonl_and_quoting(tmp_path, monkeypatch, jsonl):
    task, _, current, empty = _task(tmp_path, jsonl=jsonl)
    service = ApplicationService(task)
    assert not validate_config(load_config(task), strict=True)[0]

    def quote_all(path):
        rows = _read(path)
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream, quoting=csv.QUOTE_ALL).writerows(rows)

    _edit(monkeypatch, quote_all)
    result = service.export(current)
    header, first, last = _read(Path(result["files"]["csv"]))
    assert header[4:6] == ["date", "code"]
    assert first[header.index("large")] == ""
    row = dict(zip(header, last, strict=True))
    assert row["tag"] == "'@label" and row["score"] == "-0.0" and len(row["large"]) == 32700
    assert row["address.city"] == "literal" and row["data.address.city"] == "b"
    assert row["lines"] == 'A,\r\n"B"\n汉字' and row["code"] == "00071"
    assert row["source_url"].endswith("/b") and row["data.source_url"] == "local label"
    assert row["empty"] == "" and row["amount"] == "10.5"
    assert ("jsonl_readback" in result["delivery"]) is jsonl
    assert result["delivery"]["records_csv_readback"] == {"status": "matched", "records": 2}
    assert any("CSV" in warning and "32700" in warning for warning in result["warnings"])
    assert service.export(empty)["delivery"]["records_csv_readback"] == {"status": "matched", "records": 0}


@pytest.mark.parametrize("value", [None, False])
def test_disabled_csv_readback_does_not_open_the_stage_for_reading(tmp_path, monkeypatch, value):
    task, _, current, _ = _task(tmp_path, verify=value)
    old = Path.open

    def guard(path, mode="r", *args, **kwargs):
        if path.name == "records.csv" and path.parent.name.startswith(".delivery-"):
            assert "r" not in mode
        return old(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    assert "records_csv_readback" not in ApplicationService(task).export(current)["delivery"]
    if value is None:
        assert "verify_records_csv" not in load_config(task).section("outputs")


@pytest.mark.parametrize("settings", [
    {"verify_records_csv": "true"}, {"verify_records_csv": 1}, {"verify_records_csv": None},
    {"csv": False}, {"csv": "yes"}, {"exporter": "custom", "verify_jsonl": False},
])
def test_invalid_csv_contract_is_rejected(tmp_path, settings):
    task, *_ = _task(tmp_path)
    raw = json.loads(task.read_text(encoding="utf-8"))
    raw["outputs"].update(settings)
    task.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ConfigParseError, match=r"outputs\.verify_records_csv"):
        load_config(task)


def test_mid_csv_cancel_preserves_visible_delivery_and_bounds_physical_reads(tmp_path, monkeypatch):
    task, old, current, _ = _task(tmp_path)
    service = ApplicationService(task)
    prior = service.export(old)
    before = {Path(p): Path(p).read_bytes() for p in prior["files"].values()}
    original = Path.open
    reads = []

    @contextmanager
    def interrupt(handle):
        with handle:
            class Reader:
                def readline(self, size):
                    assert 0 < size < 8192
                    reads.append(size)
                    if len(reads) == 3:
                        raise CancelledError
                    return handle.readline(size)

            yield Reader()

    def guard(path, mode="r", *args, **kwargs):
        handle = original(path, mode, *args, **kwargs)
        if "r" in mode and path.name == "records.csv" and path.parent.name.startswith(".delivery-"):
            return interrupt(handle)
        return handle

    monkeypatch.setattr(Path, "open", guard)
    with pytest.raises(CancelledError):
        service.export(current)
    assert len(reads) == 3 and all(p.read_bytes() == data for p, data in before.items())
    assert not list((tmp_path / "work/output").rglob(".delivery-*"))


def test_opt_in_checks_prior_unverified_receipt_once(tmp_path, monkeypatch):
    task, _, current, _ = _task(tmp_path, verify=None)
    cfg = load_config(task)
    with Pipeline(cfg) as pipeline:
        old = pipeline._run_exports(current)
        content = Path(old["files"]["csv"]).read_bytes()
        assert "records_csv_readback" not in old["delivery"]
        cfg.section("outputs")["verify_records_csv"] = True
        seen = []
        _edit(monkeypatch, lambda path: seen.append(path.read_bytes()))
        checked = pipeline._run_exports(current)
        again = pipeline._run_exports(current)
        assert seen == [content]
        assert again["delivery"] == checked["delivery"]
        assert again["delivery"]["records_csv_readback"] == {"status": "matched", "records": 2}


def test_csv_verification_only_sees_the_approved_projection(tmp_path, monkeypatch):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    task, _, current, _ = _task(tmp_path)
    raw = json.loads(task.read_text(encoding="utf-8"))
    raw["outputs"]["privacy"] = {"rules": [{"path": ["tag"], "action": "remove"}]}
    task.write_text(json.dumps(raw), encoding="utf-8")
    result = ApplicationService(task).export(current)
    assert result["privacy"]["counts"] == {"field": 2}
    assert "tag" not in _read(Path(result["files"]["csv"]))[0]
    assert result["delivery"]["records_csv_readback"]["records"] == 2


def test_short_invalid_last_record_reports_the_right_logical_position(tmp_path, monkeypatch):
    task, old, current, _ = _task(tmp_path)
    with StateStore(tmp_path / "work/state.sqlite3") as state, state.conn:
        state.conn.execute("UPDATE records SET data_json=? WHERE run_id=?", (json.dumps({"x": "a\rb"}), current))
    service = ApplicationService(task)
    before = service.export(old)
    previous = Path(before["files"]["csv"]).read_bytes()

    def damage(path):
        body = path.read_bytes()
        assert len(body) < 500 and body.count(b'a\rb') == 2
        path.write_bytes(body[:-2] + b"\xff\r\n")

    _edit(monkeypatch, damage)
    with pytest.raises(ValueError, match=r"records\.csv 第 3 "):
        service.export(current)
    assert Path(before["files"]["csv"]).read_bytes() == previous


def test_csv_text_safety_and_precision_match_the_existing_contract(tmp_path):
    task, _, current, _ = _task(tmp_path, jsonl=False)
    cells = {"long": "x" * 32700, "safe": "@label" + "y" * 32700, "science": "-1.25e+09",
             "id": 123456789012345678901, "bare_cr": "one\rtwo", "missing": None, "utf": "换" * 10000}
    with StateStore(tmp_path / "work/state.sqlite3") as state, state.conn:
        state.conn.execute("UPDATE records SET data_json=? WHERE run_id=?", (json.dumps(cells), current))
    result = ApplicationService(task).export(current)
    rows = _read(Path(result["files"]["csv"]))
    first = dict(zip(rows[0], rows[1], strict=True))
    assert first["safe"] == "'" + cells["safe"][:32700] and first["missing"] == ""
    assert first["id"] == "123456789012345678901"
    assert all(first[name] == cells[name] for name in ("long", "science", "bare_cr", "utf"))
    assert result["delivery"]["records_csv_readback"]["records"] == 2


def test_wrong_writer_projection_is_not_its_own_reference(tmp_path, monkeypatch):
    task, old, current, _ = _task(tmp_path)
    service = ApplicationService(task)
    original = Path(service.export(old)["files"]["csv"]).read_bytes()
    write_rows = exporters._write_rows

    def incorrect(handle, headers, rows):
        if Path(handle.name).name == "records.csv":
            headers = [key for key in headers if key != "date"]
        return write_rows(handle, headers, rows)

    monkeypatch.setattr(exporters, "_write_rows", incorrect)
    with pytest.raises(ValueError, match=r"records\.csv 第 1 "):
        service.export(current)
    assert (tmp_path / "work/output/records.csv").read_bytes() == original


def test_persisted_stop_inside_csv_readback_ends_before_replacement(tmp_path, monkeypatch):
    from omnicrawler.pipeline import csv_readback

    source = tmp_path / "items.json"
    path = tmp_path / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "offline", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": {"jsonl": False, "csv": True, "xlsx": False, "verify_records_csv": True},
        "egress": {"enabled": False},
    }), encoding="utf-8")
    source.write_bytes(b'[{"id":"first"}]')
    with Pipeline(load_config(path)) as previous:
        prior = previous.run()
        key = prior["run_id"] + ":export:default"
        receipt = previous.state.export_commit(key)
    files = {Path(p): Path(p).read_bytes() for p in prior["export"]["files"].values()}
    source.write_text(json.dumps([{"id": f"{n:05d}"} for n in range(300)]), encoding="utf-8")
    expected = csv_readback._expect
    seen = 0
    with Pipeline(load_config(path)) as pipeline:
        def stop(stream, row):
            nonlocal seen
            expected(stream, row)
            seen += 1
            if seen == 2:
                pipeline.run_control.request_stop()

        monkeypatch.setattr(csv_readback, "_expect", stop)
        monkeypatch.setattr(exporters, "_publish_delivery", lambda *a, **k: pytest.fail("entered publication"))
        current = pipeline.run()
        assert current["status"] == "cancelled" and 2 <= seen <= 256
        assert current["export"]["delivery_outcome"] == {"status": "not_published", "reason": "cancelled"}
        assert pipeline.state.export_commit(key) == receipt
        assert pipeline.state.export_receipt_status(current["run_id"] + ":export:default") != "succeeded"
    assert all(p.read_bytes() == data for p, data in files.items())
    assert not list((tmp_path / "work/output").glob(".delivery-*"))


@pytest.mark.parametrize("enabled", [True, False])
def test_check_reuses_the_only_approved_record_read(tmp_path, monkeypatch, enabled):
    task, _, current, _ = _task(tmp_path, verify=enabled)
    open_rows = StateStore.delivery_record_rows
    reads = []

    def observe(state, run_id, **kwargs):
        reads.append(run_id)
        return open_rows(state, run_id, **kwargs)

    monkeypatch.setattr(StateStore, "delivery_record_rows", observe)
    result = ApplicationService(task).export(current)
    assert reads == [current]
    assert ("records_csv_readback" in result["delivery"]) is enabled


def test_readback_rejects_a_replacement_primary_before_calling_it(tmp_path, monkeypatch):
    task, _, current, _ = _task(tmp_path, jsonl=False)
    with Pipeline(load_config(task)) as pipeline:
        monkeypatch.setitem(pipeline.registry.exporters, "default", lambda *a, **k: pytest.fail("called"))
        with pytest.raises(ValueError, match=r"outputs\.verify_records_csv"):
            pipeline._run_exports(current)


def test_empty_csv_header_is_verified_before_replacement(tmp_path, monkeypatch):
    task, old, _, empty = _task(tmp_path)
    service = ApplicationService(task)
    prior = Path(service.export(old)["files"]["csv"])
    original = prior.read_bytes()
    _edit(monkeypatch, lambda path: path.write_bytes(b""))
    with pytest.raises(ValueError, match=r"records\.csv 第 1 "):
        service.export(empty)
    assert prior.read_bytes() == original
