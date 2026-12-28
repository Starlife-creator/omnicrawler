"""The built-in workbook's main worksheet must match the approved record snapshot."""
from __future__ import annotations

import json
import sys
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config, validate_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.pipeline import Pipeline, exporters
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

openpyxl = pytest.importorskip("openpyxl")


def _task(root, *, verify=True, other_formats=False):
    task = root / "task.json"
    outputs = {"xlsx": True, "csv": other_formats, "jsonl": other_formats,
               "verify_records_csv": other_formats, "verify_jsonl": other_formats}
    if verify is not None:
        outputs["verify_records_xlsx"] = verify
    task.write_text(json.dumps({
        "project": {"name": "sheets", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["data.json"]},
        "egress": {"enabled": False},
        "extract": {"mode": "json", "fields": {"date": {"path": "date"}, "code": {"path": "code"}}},
        "outputs": outputs,
    }), encoding="utf-8")
    (root / "data.json").write_bytes(b"[]")
    with StateStore(root / "work/state.sqlite3") as state:
        old, current, empty = (state.start_run("sheets", str(task)) for _ in range(3))
        with state.conn:
            for key, rid in (("old", old), ("a", current), ("b", current)):
                data = {"code": "00071", "date": "2026-12-12", "amount": 10.5, "valid": True,
                        "lines": "A,\nB\n汉字", "list": [False, None, "abc"], "score": -0.0,
                        "id": 123456789012345678901, "fraction": 1.2345678901234567,
                        "source_url": "local label", "address": {"city": key}, "tag": "=1+1", "empty": None}
                if key == "b":
                    data.update({"address.city": "literal", "large": "x" * 33000})
                state.conn.execute(
                    "INSERT INTO records(record_id,run_id,request_fingerprint,source_url,record_type,"
                    "data_json,evidence_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (key, rid, "fp-" + key, "https://example.invalid/" + key, "sample",
                     json.dumps(data), "{}", "2026-12-12"),
                )
    return task, old, current, empty


def _edit(monkeypatch, change):
    build = exporters.build_quality_report

    def after_close(*args, **kwargs):
        result = build(*args, **kwargs)
        path = kwargs["output_dir"] / "extraction_results.xlsx"
        assert path.parent.name.startswith(".delivery-")
        change(path)
        return result

    monkeypatch.setattr(exporters, "build_quality_report", after_close)


def _corrupt(path, fault):
    # Rewriting through the worksheet API can silently strip unrelated empty
    # cells. Change just the selected XML element and preserve every other part.
    from copy import deepcopy
    from xml.etree import ElementTree
    from zipfile import ZipFile

    if fault == "broken":
        path.write_bytes(b"not a workbook: private")
        return
    if fault == "sheet":
        with closing(openpyxl.load_workbook(path)) as book:
            book["结构化记录"].title = "private"
            book.save(path)
        return
    with ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    name = "xl/worksheets/sheet1.xml"
    root = ElementTree.fromstring(parts[name])
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    table = root.find(ns + "sheetData")
    assert table is not None
    if fault == "untouched" and len(table) == 1:
        return
    header, first, last = table
    if fault == "merge":
        ElementTree.SubElement(ElementTree.SubElement(root, ns + "mergeCells", count="1"), ns + "mergeCell", ref="A2:B2")
    elif fault == "hyperlink":
        blank = first[[c[0][0].text for c in header].index("empty")]
        ElementTree.SubElement(ElementTree.SubElement(root, ns + "hyperlinks"), ns + "hyperlink",
                               ref=blank.attrib["r"], location="A2")
    elif fault == "warning":
        # Deliberately give the reader an invalid print area. Its warning can
        # include raw cell text even if the later value mismatch is sanitized.
        metadata = ElementTree.fromstring(parts["xl/workbook.xml"])
        names = metadata.find(ns + "definedNames")
        if names is None:
            names = ElementTree.SubElement(metadata, ns + "definedNames")
        ElementTree.SubElement(names, ns + "definedName", name="_xlnm.Print_Area",
                               localSheetId="0").text = "PRIVATE-WORKBOOK-VALUE"
        parts["xl/workbook.xml"] = ElementTree.tostring(metadata, encoding="utf-8")
        last[0][0][0].text = "mismatch"
    elif fault in {"data-style", "header-style", "date-style", "base-style"}:
        amount = last[[c[0][0].text for c in header].index("amount")]
        if fault == "data-style":
            amount.set("s", "999")
        elif fault == "header-style":
            header[0].set("s", "999")
        else:
            styles = ElementTree.fromstring(parts["xl/styles.xml"])
            formats = styles.find(ns + "cellXfs")
            assert formats is not None
            if fault == "date-style":
                amount.set("s", str(len(formats)))
                formats.append(deepcopy(formats[0]))
                formats.set("count", str(len(formats)))
            formats[-1 if fault == "date-style" else 0].set("numFmtId", "14")
            parts["xl/styles.xml"] = ElementTree.tostring(styles, encoding="utf-8")
    elif fault == "missing":
        table.remove(last)
    elif fault == "extra":
        table.append(deepcopy(last))  # Duplicate physical row, even the same row number.
    elif fault in {"dimension", "width"}:
        from openpyxl.utils.cell import get_column_letter

        limit = f"{get_column_letter(len(header))}2" if fault == "dimension" else "B3"
        root.insert(0, ElementTree.Element(ns + "dimension", ref=f"A1:{limit}"))
    elif fault == "header":
        header[0][0][0].text = "private"
    elif fault == "error-cell":
        cell = last[[c[0][0].text for c in header].index("code")]
        cell[:] = []
        cell.set("t", "e")
        ElementTree.SubElement(cell, ns + "v").text = "#N/A"
    elif fault == "order":
        first[0][0][0].text = "b"
        last[0][0][0].text = "a"
    elif fault == "extra-cell":
        last.append(deepcopy(last[0]))
    elif fault != "untouched":
        columns = [c[0][0].text for c in header]
        cell = last[columns.index(fault)]
        cell[:] = []
        if fault == "tag":
            cell.set("t", "str")
            ElementTree.SubElement(cell, ns + "f").text = "1+1"
            ElementTree.SubElement(cell, ns + "v").text = "'=1+1"
        elif fault in {"code", "valid", "id"}:
            cell.set("t", "n")
            ElementTree.SubElement(cell, ns + "v").text = {"code": "71", "valid": "1", "id": "123456789012345678901"}[fault]
        else:
            cell.set("t", "inlineStr")
            ElementTree.SubElement(ElementTree.SubElement(cell, ns + "is"), ns + "t").text = "10.5" if fault == "amount" else "private"
    parts[name] = ElementTree.tostring(root, encoding="utf-8").replace(b"\r", b"&#13;")
    with ZipFile(path, "w") as archive:
        for name, data in parts.items():
            archive.writestr(name, data)


@pytest.mark.parametrize("route", ["direct", "receipt", "private"])
@pytest.mark.parametrize("fault", [
    "missing", "extra", "header", "order", "sheet", "broken", "merge", "hyperlink", "source_url", "data.address.city", "dimension", "extra-cell",
    "code", "amount", "valid", "id", "empty", "tag", "data-style", "header-style", "date-style", "base-style", "width",
])
def test_wrong_workbook_never_replaces_prior_delivery(tmp_path, monkeypatch, route, fault):
    task, old, current, _ = _task(tmp_path, other_formats=True)
    with Pipeline(load_config(task)) as pipeline:
        prior = pipeline._run_exports(old)
        receipt = pipeline.state.export_commit(f"{old}:export:default")
    before = {Path(p): (Path(p).read_bytes(), Path(p).stat().st_mtime_ns) for p in prior["files"].values()}
    _edit(monkeypatch, lambda path: _corrupt(path, fault))
    row = {"header": 1, "broken": 1, "sheet": 1, "dimension": 1, "width": 1, "header-style": 1,
           "base-style": 1, "order": 2, "extra": 4}.get(fault, 3)
    cause = "合并单元格或超链接" if fault in {"merge", "hyperlink"} else f"第 {row} 行"
    with pytest.raises(ValueError, match=rf"extraction_results\.xlsx.*{cause}.*未发布") as err:
        if route == "direct":
            ApplicationService(task).export(current)
        elif route == "receipt":
            with Pipeline(load_config(task)) as pipeline:
                pipeline._run_exports(current)
        else:
            destination = tmp_path / "work/output/delivery-attempts/required-isolated"
            destination.mkdir(parents=True)
            with StateStore(tmp_path / "work/state.sqlite3") as state:
                exporters._observed_export(load_config(task), state, current, destination=destination)
    assert "private" not in str(err.value) and str(tmp_path) not in str(err.value)
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == data for p, data in before.items())
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        assert state.export_commit(f"{old}:export:default") == receipt
        if route == "receipt":
            assert state.export_receipt_status(f"{current}:export:default") == "failed"
    assert not list((tmp_path / "work/output").rglob(".delivery-*"))
    assert not list((tmp_path / "work/output").rglob("required-*/extraction_results.xlsx"))


@pytest.mark.parametrize("other", [True, False])
def test_main_sheet_preserves_existing_projection_and_reports_only_verified_rows(tmp_path, other, monkeypatch):
    task, _, current, empty = _task(tmp_path, other_formats=other)
    assert not validate_config(load_config(task), strict=True)[0]
    if other:
        _edit(monkeypatch, lambda path: _corrupt(path, "untouched"))
    result = ApplicationService(task).export(current)
    with closing(openpyxl.load_workbook(result["files"]["xlsx"], read_only=True)) as book:
        header, first, last = book["结构化记录"].values
        assert header[4:6] == ("date", "code")
        assert first[header.index("large")] is None
        row = dict(zip(header, last, strict=True))
        assert row["tag"] == "'=1+1" and row["valid"] is True and len(row["large"]) == 32700
        assert row["address.city"] == "literal" and row["data.address.city"] == "b"
        assert row["lines"] == "A,\nB\n汉字" and row["code"] == "00071"
        assert row["source_url"].endswith("/b") and row["data.source_url"] == "local label"
        assert row["id"] == "123456789012345678901" and row["empty"] is None and row["amount"] == 10.5
    assert ("jsonl_readback" in result["delivery"]) is other
    assert ("records_csv_readback" in result["delivery"]) is other
    assert result["delivery"]["records_xlsx_readback"] == {"status": "matched", "records": 2}
    assert any("XLSX" in warning and "32700" in warning for warning in result["warnings"])
    zero = ApplicationService(task).export(empty)
    assert zero["delivery"]["records_xlsx_readback"] == {"status": "matched", "records": 0}


@pytest.mark.parametrize("verify", [None, False])
def test_omitted_or_disabled_check_never_opens_workbook(tmp_path, monkeypatch, verify):
    task, _, current, _ = _task(tmp_path, verify=verify)
    monkeypatch.setattr(openpyxl, "load_workbook", lambda *a, **kw: pytest.fail("unexpected workbook read"))
    result = ApplicationService(task).export(current)
    assert "xlsx" in result["files"] and "records_xlsx_readback" not in result["delivery"]


@pytest.mark.parametrize("settings", [
    {"verify_records_xlsx": "true"}, {"verify_records_xlsx": 1}, {"verify_records_xlsx": None},
    {"xlsx": False}, {"xlsx": "yes"}, {"exporter": "replacement"},
])
def test_invalid_xlsx_readback_config_is_rejected(tmp_path, settings):
    path, *_ = _task(tmp_path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["outputs"].update(settings)
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ConfigParseError, match=r"outputs\.verify_records_xlsx"):
        load_config(path)


@pytest.mark.parametrize("kind", ["redis", "scrapy"])
def test_unsupported_source_rejects_xlsx_readback(tmp_path, kind):
    task, *_ = _task(tmp_path)
    config = load_config(task)
    config.section("source")["kind"] = kind
    assert any("outputs.verify_records_xlsx" in e for e in validate_config(config)[0])


def test_replaced_default_cannot_claim_a_match(tmp_path, monkeypatch):
    task, _, current, _ = _task(tmp_path)
    with Pipeline(load_config(task)) as pipeline:
        monkeypatch.setitem(pipeline.registry.exporters, "default", lambda *a, **kw: pytest.fail("unexpected call"))
        with pytest.raises(ValueError, match="verify_records_xlsx"):
            pipeline._run_exports(current)


def test_verification_requires_excel_support_and_sanitizes_reader_errors(tmp_path, monkeypatch, capsys, caplog):
    import sys

    from omnicrawler.cli import main

    task, old, current, _ = _task(tmp_path, other_formats=True)
    prior = ApplicationService(task).export(old)
    before = {Path(p): Path(p).read_bytes() for p in prior["files"].values()}
    with monkeypatch.context() as missing:
        missing.setitem(sys.modules, "openpyxl", None)
        with pytest.raises(ValueError, match="verify_records_xlsx.*openpyxl"):
            ApplicationService(task).export(current)

    def unreadable(*a, **kw):
        raise RuntimeError("private-reader-text")

    monkeypatch.setattr(openpyxl, "load_workbook", unreadable)
    with pytest.raises(SystemExit) as stopped:
        main(["export", "-c", str(task), "--run-id", current, "--json"])
    out, err = capsys.readouterr()
    assert stopped.value.code == 1 and not json.loads(out)["ok"] and "extraction_results.xlsx" in out
    assert "private-reader-text" not in out + err + caplog.text
    with Pipeline(load_config(task)) as pipeline:
        with pytest.raises(ValueError, match="未发布"):
            pipeline._run_exports(current)
        receipt = pipeline.state.export_commit(f"{current}:export:default")
        assert receipt["status"] == "failed" and "private-reader-text" not in str(receipt)
    assert all(p.read_bytes() == data for p, data in before.items())


def test_cli_does_not_leak_raw_workbook_warnings(tmp_path, monkeypatch, capsys, caplog, recwarn):
    from omnicrawler.cli import main

    task, old, current, _ = _task(tmp_path)
    prior = ApplicationService(task).export(old)
    before = {Path(p): (Path(p).read_bytes(), Path(p).stat().st_mtime_ns) for p in prior["files"].values()}
    _edit(monkeypatch, lambda path: _corrupt(path, "warning"))
    with pytest.raises(SystemExit) as stopped:
        main(["export", "-c", str(task), "--run-id", current, "--json"])
    out, err = capsys.readouterr()
    assert stopped.value.code == 1 and not json.loads(out)["ok"] and "extraction_results.xlsx" in out
    assert "PRIVATE-WORKBOOK-VALUE" not in out + err + caplog.text + str([w.message for w in recwarn])
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == data for p, data in before.items())


def test_receipt_created_before_readback_support_is_rechecked_once(tmp_path, monkeypatch):
    from omnicrawler.pipeline import _exports

    task, _, current, _ = _task(tmp_path)
    with Pipeline(load_config(task)) as pipeline:
        # Simulate an older exporter that ignored the key but hashed the same config.
        with monkeypatch.context() as previous:
            for module in (_exports, exporters):
                previous.setattr(module, "verify_records_xlsx_requested", lambda *_: False)
            old = pipeline._run_exports(current)
            assert "records_xlsx_readback" not in old["delivery"]
        seen = []
        _edit(monkeypatch, lambda path: seen.append(path.name))
        checked = pipeline._run_exports(current)
        reused = pipeline._run_exports(current)
        assert seen == ["extraction_results.xlsx"]
        assert checked["delivery"] == reused["delivery"]
        assert reused["delivery"]["records_xlsx_readback"] == {"status": "matched", "records": 2}


def test_verifier_uses_one_approved_snapshot_and_no_second_redaction(tmp_path, monkeypatch):
    task, _, current, _ = _task(tmp_path)
    raw = json.loads(task.read_text(encoding="utf-8"))
    raw["outputs"]["privacy"] = {"rules": [{"path": ["tag"], "action": "remove"}]}
    task.write_text(json.dumps(raw), encoding="utf-8")
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    open_rows = StateStore.delivery_record_rows
    reads = []

    def record(state, run_id, **kwargs):
        reads.append(run_id)
        return open_rows(state, run_id, **kwargs)

    monkeypatch.setattr(StateStore, "delivery_record_rows", record)
    result = ApplicationService(task).export(current)
    assert reads == [current] and result["privacy"]["counts"] == {"field": 2}
    with closing(openpyxl.load_workbook(result["files"]["xlsx"], read_only=True)) as book:
        values = list(book["结构化记录"].values)
        assert "tag" not in values[0] and "=1+1" not in str(values)
    assert result["delivery"]["records_xlsx_readback"]["records"] == 2


def test_workbook_writer_is_not_its_own_reference(tmp_path, monkeypatch):
    task, old, current, _ = _task(tmp_path)
    service = ApplicationService(task)
    file = Path(service.export(old)["files"]["xlsx"])
    prior = file.read_bytes()
    original = exporters._excel_cell
    monkeypatch.setattr(exporters, "_excel_cell", lambda v: "71" if v == "00071" else original(v))
    with pytest.raises(ValueError, match="第 2 行"):
        service.export(current)
    assert file.read_bytes() == prior


def test_stop_inside_readback_is_not_misreported_as_bad_xlsx(tmp_path, monkeypatch):
    from omnicrawler.pipeline import xlsx_readback

    source = tmp_path / "items.json"
    path = tmp_path / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "offline", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": {"jsonl": False, "csv": False, "xlsx": True, "verify_records_xlsx": True},
        "egress": {"enabled": False},
    }), encoding="utf-8")
    source.write_bytes(b'[{"id":"first"}]')
    with Pipeline(load_config(path)) as previous:
        prior = previous.run()
        key = prior["run_id"] + ":export:default"
        receipt = previous.state.export_commit(key)
    files = {Path(p): Path(p).read_bytes() for p in prior["export"]["files"].values()}
    source.write_text(json.dumps([{"id": f"{n:05d}"} for n in range(300)]), encoding="utf-8")
    rows = xlsx_readback._rows
    seen = []
    with Pipeline(load_config(path)) as pipeline:
        def stop(*args):
            for row in rows(*args):
                seen.append(row.get("r"))
                if len(seen) == 2:
                    pipeline.run_control.request_stop()
                yield row

        monkeypatch.setattr(xlsx_readback, "_rows", stop)
        monkeypatch.setattr(exporters, "_publish_delivery", lambda *a, **kw: pytest.fail("entered publication"))
        current = pipeline.run()
        assert current["status"] == "cancelled" and 2 <= len(seen) <= 256
        assert current["export"]["delivery_outcome"] == {"status": "not_published", "reason": "cancelled"}
        assert pipeline.state.export_commit(key) == receipt
        assert pipeline.state.export_receipt_status(current["run_id"] + ":export:default") != "succeeded"
    assert all(p.read_bytes() == data for p, data in files.items())
    assert not list((tmp_path / "work/output").glob(".delivery-*"))


def test_crlf_loss_is_not_silently_accepted_on_alternate_xml_writers(tmp_path):
    # An XML backend may emit literal CRLF, which an ordinary XLSX reader
    # normalizes to LF. Measure the existing writer; don't silently normalize
    # the approved reference or change the output format to make it pass.
    path, _, current, _ = _task(tmp_path, verify=False)
    expected = "a\r\nb\rc"
    with StateStore(tmp_path / "work/state.sqlite3") as state, state.conn:
        state.conn.execute("UPDATE records SET data_json=? WHERE run_id=?", (json.dumps({"cr": expected}), current))
    previous = ApplicationService(path).export(current)
    workbook = Path(previous["files"]["xlsx"])
    before = workbook.read_bytes(), workbook.stat().st_mtime_ns
    with closing(openpyxl.load_workbook(workbook, read_only=True)) as book:
        header, first, _ = book["结构化记录"].values
        observed = first[header.index("cr")]
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["outputs"]["verify_records_xlsx"] = True
    path.write_text(json.dumps(raw), encoding="utf-8")
    if observed == expected:
        assert ApplicationService(path).export(current)["delivery"]["records_xlsx_readback"]["records"] == 2
    else:
        # On Windows, et_xmlfile writes a\r\r\nb\rc for a\r\nb\rc.
        # XML readers return two LFs there, versus one on Linux.
        windows_fallback = sys.platform == "win32" and not openpyxl.xml.LXML
        assert observed == ("a\n\nb\nc" if windows_fallback else "a\nb\nc")
        with pytest.raises(ValueError, match="第 2 行"):
            ApplicationService(path).export(current)
        assert before == (workbook.read_bytes(), workbook.stat().st_mtime_ns)


def test_empty_sheet_must_still_have_approved_headers(tmp_path, monkeypatch):
    task, old, _, empty = _task(tmp_path)
    service = ApplicationService(task)
    prior = Path(service.export(old)["files"]["xlsx"])
    before = prior.read_bytes(), prior.stat().st_mtime_ns

    def break_header(path):
        with closing(openpyxl.load_workbook(path)) as book:
            book["结构化记录"]["A1"] = "wrong"
            book.save(path)

    _edit(monkeypatch, break_header)
    with pytest.raises(ValueError, match="第 1 行"):
        service.export(empty)
    assert (prior.read_bytes(), prior.stat().st_mtime_ns) == before


@pytest.mark.parametrize("verify", [True, False])
def test_excel_error_literals_are_strings_in_headers_and_data(tmp_path, verify):
    task, _, current, _ = _task(tmp_path, verify=verify, other_formats=True)
    labels = ("#N/A", "#DIV/0!", "#REF!", "#VALUE!", "#NAME?", "#NULL!", "#NUM!", "#normal", "0017", "1E3")
    data = {"#REF!": "label", **{f"v{i}": value for i, value in enumerate(labels)}}
    with Pipeline(load_config(task)) as pipeline:
        with pipeline.state.conn:
            pipeline.state.conn.execute("UPDATE records SET data_json=? WHERE run_id=?", (json.dumps(data), current))
        result = pipeline._run_exports(current)
    if verify:
        assert result["delivery"]["records_xlsx_readback"] == {"status": "matched", "records": 2}
    else:
        assert "records_xlsx_readback" not in result["delivery"]
    with closing(openpyxl.load_workbook(result["files"]["xlsx"], read_only=True, data_only=False)) as book:
        header, *records = book["结构化记录"].rows
        names = [c.value for c in header]
        assert header[names.index("#REF!")].data_type == "s"
        for row in records:
            for i, expected in enumerate(labels):
                cell = row[names.index(f"v{i}")]
                assert (cell.value, cell.data_type) == (expected, "s")


def test_error_cell_with_identical_display_is_rejected_before_publication(tmp_path, monkeypatch):
    task, old, current, _ = _task(tmp_path, other_formats=True)
    with Pipeline(load_config(task)) as pipeline:
        prior = pipeline._run_exports(old)
        receipt = pipeline.state.export_commit(f"{old}:export:default")
        before = {Path(p): (Path(p).read_bytes(), Path(p).stat().st_mtime_ns) for p in prior["files"].values()}
        with pipeline.state.conn:
            pipeline.state.conn.execute("UPDATE records SET data_json=? WHERE run_id=?",
                                        (json.dumps({"code": "#N/A"}), current))
        _edit(monkeypatch, lambda path: _corrupt(path, "error-cell"))
        with pytest.raises(ValueError, match="第 3 行"):
            pipeline._run_exports(current)
        assert pipeline.state.export_commit(f"{old}:export:default") == receipt
        assert pipeline.state.export_receipt_status(f"{current}:export:default") == "failed"
        assert all((p.read_bytes(), p.stat().st_mtime_ns) == pin for p, pin in before.items())
        assert not list((tmp_path / "work/output").glob(".delivery-*"))
