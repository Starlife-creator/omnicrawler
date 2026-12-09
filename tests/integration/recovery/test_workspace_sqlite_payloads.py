"""Workspace packages preserve standalone data files as well as live SQLite state."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import sys
import zipfile
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.workspace import WorkspaceManager
from omnicrawler.sources.local_files import declared_files
from omnicrawler.state import StateStore


def _workspace_cli(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["omnicrawler", "--json", "workspace", *map(str, args)])
    main()
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(("journal_mode", "kind", "objects"), [
    ("delete", "full", "."),
    ("wal", "complete", "saved observations"),
])
def test_sqlite_input_observation_and_attachment_keep_the_original_bytes(
    tmp_path, monkeypatch, capsys, journal_mode, kind, objects,
):
    project = tmp_path / "source"
    source = project / "work" / "inputs" / "public-library.sqlite3"
    source.parent.mkdir(parents=True)
    with closing(sqlite3.connect(source)) as db, db:
        assert db.execute(f"PRAGMA journal_mode={journal_mode}").fetchone() == (journal_mode,)
        db.execute("CREATE TABLE books(title TEXT)")
        db.execute("INSERT INTO books VALUES ('Atlas')")
    original = source.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    config = project / "task.yaml"
    config.write_text(yaml.safe_dump({
        "project": {"name": "local dataset", "task_id": "library", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_root": "work/inputs", "local_files": [source.name]},
        "storage": {"objects": {"local_directory": objects}},
        "outputs": {"jsonl": False, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    result = ApplicationService(config).run()
    assert result["status"] == "succeeded"
    assert WorkspaceManager(load_config(config)).health()["artifacts"]["valid"] == 1

    if objects != ".":
        # An old observation remains byte evidence after choosing a new object folder.
        settings = yaml.safe_load(config.read_text(encoding="utf-8"))
        settings["storage"]["objects"]["local_directory"] = "future observations"
        config.write_text(yaml.safe_dump(settings), encoding="utf-8")

    package = tmp_path / "workspace.zip"
    _workspace_cli(monkeypatch, capsys, "package", "--kind", kind, "-c", config, "--target", package)
    with zipfile.ZipFile(package) as archive:
        assert archive.read("project/workspace/inputs/" + source.name) == original
    project.rename(tmp_path / "source-offline")
    moved = tmp_path / "moved"
    report = _workspace_cli(monkeypatch, capsys, "import", "--target", package, "--destination", moved)
    assert not report["review_required"]
    restored = load_config(moved / "config.yaml")
    [declared] = declared_files(restored).values()
    assert declared == restored.workspace / "inputs" / source.name
    with StateStore(restored.workspace / "state.sqlite3") as state:
        [response] = state.rows("SELECT raw_path,content_sha256 FROM responses")
        [attachment] = state.rows("SELECT local_path,sha256 FROM artifacts")
    assert response["content_sha256"] == attachment["sha256"] == digest
    for path in (declared, Path(response["raw_path"]), Path(attachment["local_path"])):
        assert path.is_relative_to(restored.workspace)
        assert path.read_bytes() == original
    assert _workspace_cli(monkeypatch, capsys, "health", "-c", restored.path)["artifacts"]["valid"] == 1


def test_workspace_package_keeps_only_committed_rows_from_a_live_wal(tmp_path, monkeypatch, capsys):
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: local, workspace: work}\nsource: {kind: file, local_root: work, local_files: [fixture.txt]}\n")
    path = tmp_path / "work" / "local services" / "index.db"
    path.parent.mkdir(parents=True)
    (tmp_path / "work" / "fixture.txt").write_text("local fixture", encoding="utf-8")
    package = tmp_path / "workspace.zip"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        db.execute("CREATE TABLE notes(title TEXT)")
        db.execute("INSERT INTO notes VALUES ('committed')")
        db.commit()
        db.execute("INSERT INTO notes VALUES ('pending')")
        if os.name == "posix":
            path.chmod(0o600)
        assert Path(str(path) + "-wal").stat().st_size > 0
        _workspace_cli(monkeypatch, capsys, "package", "-c", config, "--target", package)

    moved = tmp_path / "restored"
    report = _workspace_cli(monkeypatch, capsys, "import", "--target", package, "--destination", moved)
    assert not report["review_required"]
    restored = moved / "workspace" / "local services" / "index.db"
    if os.name == "posix":
        with zipfile.ZipFile(package) as archive:
            assert stat.S_IMODE(archive.getinfo("project/workspace/local services/index.db").external_attr >> 16) == 0o600
        assert stat.S_IMODE(restored.stat().st_mode) == 0o600
    assert not Path(str(restored) + "-wal").exists() and not Path(str(restored) + "-shm").exists()
    with closing(sqlite3.connect(restored)) as db:
        assert db.execute("SELECT title FROM notes").fetchall() == [("committed",)]


def test_declared_sqlite_input_with_live_wal_does_not_replace_the_last_backup(tmp_path, monkeypatch, capsys):
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: local, root: project, workspace: work}\n"
                      "source: {kind: file, local_root: project/work, local_files: [catalog.db]}\n")
    database = tmp_path / "project" / "work" / "catalog.db"
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE books(title TEXT)")
    package = tmp_path / "backup.zip"
    args = ("package", "-c", config, "--target", package)
    _workspace_cli(monkeypatch, capsys, *args)
    previous = package.read_bytes()
    with closing(sqlite3.connect(database)) as db:
        db.execute("INSERT INTO books VALUES ('Newly committed')")
        db.commit()
        with pytest.raises(SystemExit):
            _workspace_cli(monkeypatch, capsys, *args)
        failure = json.loads(capsys.readouterr().out)
        assert failure["exit_code"] != 0 and "静态副本" in failure["error"]["message"]
        assert package.read_bytes() == previous
    _workspace_cli(monkeypatch, capsys, *args)
    with zipfile.ZipFile(package) as archive:
        assert archive.read("project/workspace/catalog.db") == database.read_bytes()
