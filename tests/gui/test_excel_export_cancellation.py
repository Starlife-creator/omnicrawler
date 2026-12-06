"""The results-view Excel export streams and publishes only completed workbooks."""
from __future__ import annotations

import tempfile
import zipfile
from importlib import import_module

import pytest

Qt = pytest.importorskip("PySide6.QtCore").Qt
openpyxl = pytest.importorskip("openpyxl")
ExportThread = import_module("omnicrawler.gui.views.result_table").ExportThread


@pytest.fixture
def export_files(tmp_path, monkeypatch):
    scratch = tmp_path / "xml-scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    source = tmp_path / "records.csv"
    source.write_text("label,value\n" + "item,1\n" * 80, encoding="utf-8")
    output = tmp_path / "export.xlsx"
    old = openpyxl.Workbook()
    old.active.append(["previous export"])
    old.save(output)
    old.close()
    return source, output, scratch


def _results(worker):
    terminals, completed = [], []
    direct = Qt.ConnectionType.DirectConnection
    worker.unified_progress.connect(
        lambda event: terminals.append(event.state) if event.state != "running" else None, direct
    )
    worker.finished_signal.connect(lambda ok, msg: completed.append((ok, msg)), direct)
    return terminals, completed


@pytest.mark.parametrize("phase", ["estimate", "rows", "zip", "before_commit"])
def test_cancel_stops_work_and_preserves_existing_artifact(export_files, monkeypatch, phase):
    source, output, scratch = export_files
    previous = output.read_bytes()
    worker = ExportThread(source, output)
    terminals, completed = _results(worker)
    stopped, continued = [], []
    if phase in {"estimate", "rows"}:
        rows = ExportThread._rows
        calls = []

        def instrument(lines, check):
            calls.append(1)
            if len(calls) != (1 if phase == "estimate" else 2):
                return rows(lines, check)

            def observed_lines():
                for n, line in enumerate(lines):
                    if n == 4:
                        worker.requestInterruption()
                        stopped.append(n)
                    yield line
                    if n >= 4:
                        continued.append(n)

            return rows(observed_lines(), check)

        monkeypatch.setattr(ExportThread, "_rows", staticmethod(instrument))
    elif phase == "zip":
        write = zipfile.ZipFile.write

        def interrupt_member(archive, filename, arcname=None, *args, **kwargs):
            if arcname and arcname.startswith("xl/worksheets/"):
                stopped.append(arcname)
                worker.requestInterruption()
                result = write(archive, filename, arcname, *args, **kwargs)
                continued.append(arcname)
                return result
            return write(archive, filename, arcname, *args, **kwargs)

        monkeypatch.setattr(zipfile.ZipFile, "write", interrupt_member)
    else:
        save = ExportThread._save_workbook

        def interrupt_after_save(book, staged, check):
            save(book, staged, check)
            assert zipfile.is_zipfile(staged)
            stopped.append(staged)
            worker.requestInterruption()

        monkeypatch.setattr(ExportThread, "_save_workbook", staticmethod(interrupt_after_save))

    worker.start()
    assert worker.wait(15_000), "interrupted export thread did not exit"
    assert len(stopped) == 1
    assert not continued, "interrupted CSV/ZIP pass kept consuming input"
    assert terminals == ["cancelled"]
    assert completed == []
    assert output.read_bytes() == previous
    assert set(output.parent.iterdir()) == {source, output, scratch}
    assert not list(scratch.iterdir())


def test_failed_save_cleans_staging_and_streaming_sheets(export_files, monkeypatch):
    source, output, scratch = export_files
    old = output.read_bytes()

    def fail(_book, staged, _check):
        assert staged != output and staged.parent == output.parent
        staged.write_bytes(b"partial archive")
        raise OSError("disk full")

    monkeypatch.setattr(ExportThread, "_save_workbook", staticmethod(fail))
    monkeypatch.setattr(ExportThread, "_ROWS_PER_SHEET", 6)
    worker = ExportThread(source, output)
    terminals, completed = _results(worker)
    worker.run()
    assert terminals == ["failed"] and completed == [(False, "disk full")]
    assert output.read_bytes() == old
    assert set(output.parent.iterdir()) == {source, output, scratch}
    assert not list(scratch.iterdir())


def test_write_only_rollover_preserves_logical_rows_and_repeats_header(export_files, monkeypatch):
    source, output, scratch = export_files
    source.write_bytes('label,value\r\n猫,"a\r\nb"\r\ntwo,2\r\nthree,3'.encode("utf-8-sig"))
    monkeypatch.setattr(ExportThread, "_ROWS_PER_SHEET", 3)
    modes = []
    constructor = openpyxl.Workbook

    def book(*args, **kwargs):
        modes.append(kwargs.get("write_only"))
        return constructor(*args, **kwargs)

    monkeypatch.setattr(openpyxl, "Workbook", book)
    worker = ExportThread(source, output)
    assert worker._estimate_rows(lambda: None) == 3
    terminals, completed = _results(worker)
    worker.run()
    assert modes == [True]
    assert terminals == ["finished"] and completed == [(True, str(output))]
    readback = openpyxl.load_workbook(output, read_only=True)
    try:
        assert readback.sheetnames == ["Sheet1", "Sheet2"]
        header = ("label", "value")
        assert list(readback["Sheet1"].values) == [header, ("猫", "a\r\nb"), ("two", "2")]
        assert list(readback["Sheet2"].values) == [header, ("three", "3")]
    finally:
        readback.close()
    assert not list(scratch.iterdir())


def test_large_file_only_samples_a_bounded_prefix(tmp_path, monkeypatch):
    source = tmp_path / "large.csv"
    source.write_bytes(b"label\n" + b"item\n" * 30000)
    worker = ExportThread(source, tmp_path / "unused.xlsx")
    seen = 0
    rows = ExportThread._rows

    def count(lines, check):
        nonlocal seen
        for row in rows(lines, check):
            seen += 1
            yield row

    monkeypatch.setattr(ExportThread, "_rows", staticmethod(count))
    assert 29000 < worker._estimate_rows(lambda: None) < 31000
    assert 0 < seen < 15000  # less than half the input was decoded for progress
