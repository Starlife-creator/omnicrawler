"""The producer's success receipt must describe a restorable archive, even on a repeat export."""

from __future__ import annotations

import hashlib
import json
import shlex
from pathlib import Path
from zipfile import ZipFile

import pytest
import yaml

from omnicrawler import cli
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.research_package import MANIFEST_NAME
from omnicrawler.state import StateStore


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
            readme = archive.read("README.txt").decode("utf-8")
            assert "No state database was included" in readme and "omnicrawler resume " not in readme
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


@pytest.mark.parametrize(("command", "absolute"), [(["research-package"], False), (["backup", "create"], True)])
def test_restored_config_selects_archived_run_even_inside_another_project(tmp_path, monkeypatch, capsys, command, absolute):
    sender = tmp_path / "sender"
    sender.mkdir()
    (sender / "prices.json").write_text('[{"id":"A","price":12}]', encoding="utf-8")
    project = {"name": "price fixture", "workspace": "custom-work"}
    if absolute:
        project.update(root=str(sender), workspace=str(sender / "custom-work"))
    definition = {
        "project": project,
        "source": {"kind": "file", "local_files": ["prices.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"price": {"path": "price"}}},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }
    source = sender / "job.yaml"
    source.write_text(json.dumps(definition), encoding="utf-8")
    finished = ApplicationService(source).run()
    assert finished["status"] == "succeeded" and finished["records"] == 1

    archive = tmp_path / "handoff.zip"
    cli.main([*command, "-c", str(source), "-o", str(archive), "--json"])
    capsys.readouterr()
    sender.rename(tmp_path / "sender-offline")
    if absolute:
        # The old absolute location now holds a different workspace, not just a missing file.
        with StateStore(sender / "custom-work" / "state.sqlite3") as state:
            later = state.start_run("unrelated later run", "other.yaml")
            state.finish_run(later, "succeeded", {})
    # Not just a different CWD: the default root discovery would choose this unrelated project.
    host = tmp_path / "another-project"
    host.mkdir()
    (host / "pyproject.toml").touch()
    restored = host / "received"
    cli.main(["backup", "restore", str(archive), "--target", str(restored), "--json"])
    assert json.loads(capsys.readouterr().out)["verified"]
    readme = (restored / "README.txt").read_text(encoding="utf-8")
    commands = [shlex.split(line) for line in readme.splitlines() if line.lstrip().startswith("omnicrawler ")]
    assert commands == [
        ["omnicrawler", "status", "-c", "project/config.redacted.yaml"],
        ["omnicrawler", "resume", "-c", "project/config.redacted.yaml"],
    ]
    monkeypatch.chdir(restored)
    config = Path(commands[0][-1])
    cli.main([*commands[0][1:], "--json"])
    status = json.loads(capsys.readouterr().out)["crawl"]
    assert status.get("latest_run", {}).get("run_id") == finished["run_id"], status
    assert status["totals"]["records"] == 1
    share = restored / "selected.zip"
    cli.main(["delivery", "create", "-c", str(config), "--run-id", finished["run_id"],
              "--field", "price", "-o", str(share), "--json"])
    assert json.loads(capsys.readouterr().out)["resources"][0]["rows"] == 1
    with ZipFile(share) as result:
        assert json.loads(result.read("records.jsonl")) == {"price": 12}

    original = yaml.safe_load((restored / "project/config.source.redacted.yaml").read_text(encoding="utf-8"))
    assert original == definition
    relocated = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert relocated == {**definition, "project": {**project, "root": ".", "workspace": "."}}
    assert not (restored / "project/prices.json").exists()
    assert not (host / "custom-work").exists()
    if not absolute:
        assert not sender.exists()
