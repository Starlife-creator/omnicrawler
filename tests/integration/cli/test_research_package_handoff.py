"""The producer's success receipt must describe a restorable archive, even on a repeat export."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from omnicrawler import cli
from omnicrawler.services.research_package import MANIFEST_NAME


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, Path]:
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: fixture, workspace: work}\n"
                      "source: {kind: local_files, local_files: [input.txt]}\n", encoding="utf-8")
    (tmp_path / "input.txt").write_text("offline", encoding="utf-8")
    output = tmp_path / "work" / "output"
    output.mkdir(parents=True)
    rows = output / "rows.jsonl"
    rows.write_bytes(b'{"revision":1}\n')
    return config, rows


@pytest.mark.parametrize("command", [["research-package"], ["backup", "create"]])
def test_rebuilding_inside_output_restores_the_new_delivery_only(tmp_path: Path, project, capsys, command):
    config, rows = project
    target = rows.parent / "handoff.zip"
    for revision in (1, 2):
        rows.write_text(f'{{"revision":{revision}}}\n', encoding="utf-8")
        cli.main([*command, "-c", str(config), "-o", str(target), "--json"])
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["sha256"] == hashlib.sha256(target.read_bytes()).hexdigest()
        with ZipFile(target) as archive:
            manifest = json.loads(archive.read(MANIFEST_NAME))
            assert set(manifest["files"]) == set(archive.namelist()) - {MANIFEST_NAME}
            assert receipt["files"] == len(manifest["files"])
            assert [n for n in manifest["files"] if n.startswith("project/output/")] == ["project/output/rows.jsonl"]
        receiver = tmp_path / f"receiver-{revision}"
        cli.main(["backup", "restore", str(target), "--target", str(receiver), "--json"])
        assert json.loads(capsys.readouterr().out)["verified"] is True
        assert (receiver / "project/output/rows.jsonl").read_bytes() == rows.read_bytes()


def test_changed_source_hashes_the_bytes_the_recipient_actually_gets(tmp_path: Path, project, capsys, monkeypatch):
    config, rows = project
    target = tmp_path / "handoff.zip"
    enter = ZipFile.__enter__

    def edit_at_writer_start(archive):
        if archive.mode == "w":
            rows.write_bytes(b'{"revision":2}\n')
        return enter(archive)

    monkeypatch.setattr(ZipFile, "__enter__", edit_at_writer_start)
    cli.main(["research-package", "-c", str(config), "-o", str(target), "--json"])
    assert json.loads(capsys.readouterr().out)["created"] == str(target)
    receiver = tmp_path / "receiver"
    cli.main(["backup", "restore", str(target), "--target", str(receiver), "--json"])
    assert json.loads(capsys.readouterr().out)["verified"] is True
    assert (receiver / "project/output/rows.jsonl").read_bytes() == b'{"revision":2}\n'


@pytest.mark.parametrize("has_predecessor", [False, True])
def test_late_zip_failure_never_publishes_the_staged_delivery(project, capsys, monkeypatch, has_predecessor):
    config, rows = project
    target = rows.parent / "handoff.zip"
    args = ["research-package", "-c", str(config), "-o", str(target), "--json"]
    if has_predecessor:
        cli.main(args)
        capsys.readouterr()
        previous = target.read_bytes()
    before = set(rows.parent.iterdir())
    close_directory = ZipFile._write_end_record

    def fail_final_directory(archive):
        if archive.mode == "w":
            raise OSError("simulated ZIP finalization failure")
        return close_directory(archive)

    monkeypatch.setattr(ZipFile, "_write_end_record", fail_final_directory)
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
    assert set(rows.parent.iterdir()) == before
    if has_predecessor:
        assert target.read_bytes() == previous
    else:
        assert not target.exists()
