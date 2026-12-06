import hashlib
import json
import sqlite3
import zipfile
from contextlib import closing
from dataclasses import replace

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.services import workspace
from omnicrawler.services.workspace import WorkspaceManager
from omnicrawler.sources.local_files import declared_files, seed
from omnicrawler.state import StateStore
from omnicrawler.state.migrations import SCHEMA_VERSION


def _local_workspace(tmp_path):
    config = tmp_path / "task.yaml"
    config.write_text(
        "project: {name: portable, workspace: work}\nsource: {seeds: [https://example.org/]}\n",
        encoding="utf-8",
    )
    manager = WorkspaceManager(load_config(config))
    manager.initialize()
    return manager


@pytest.mark.parametrize("report_path", ["relocation.json", "Relocation.JSON", "relocation.json/marker"])
def test_import_keeps_archived_metadata_and_relocation_payload(tmp_path, report_path):
    manager = _local_workspace(tmp_path)
    payload = manager.root / report_path
    payload.parent.mkdir(parents=True, exist_ok=True)
    payload.write_bytes(b"preexisting relocation contents")
    package = tmp_path / "workspace.zip"
    manager.package(package)
    destination = tmp_path / "restored"
    result = WorkspaceManager.import_package(package, destination)
    assert (destination / "workspace" / report_path).read_bytes() == payload.read_bytes()
    with zipfile.ZipFile(package) as archive:
        assert (destination / "workspace" / "workspace.json").read_bytes() == archive.read(
            "project/workspace/workspace.json"
        )
    saved_report = json.loads((destination / "relocation.json").read_bytes())
    assert result["relocation_report"] == str(destination / "relocation.json")
    assert saved_report["package_sha256"] == result["package_sha256"]
    assert saved_report["config"] == str(destination / "config.yaml")


@pytest.mark.parametrize("version", [1, SCHEMA_VERSION + 10], ids=["same-looking-table", "newer-own-version"])
@pytest.mark.parametrize("database_path", ["raw/state.sqlite3", "state.sqlite3"])
def test_import_keeps_non_omnicrawler_sqlite_bytes_and_version(tmp_path, version, database_path):
    manager = _local_workspace(tmp_path)
    raw = manager.root / "raw" / "payload.txt"
    raw.write_bytes(b"synthetic reference")
    digest = hashlib.sha256(raw.read_bytes()).hexdigest()
    with closing(sqlite3.connect(manager.root / database_path)) as db, db:
        db.execute(f"PRAGMA user_version={version}")
        db.execute("CREATE TABLE artifacts (id INTEGER, local_path TEXT, sha256 TEXT)")
        db.execute("INSERT INTO artifacts VALUES (1, ?, ?)", (str(raw), digest))
    package = tmp_path / "workspace.zip"
    manager.package(package)
    destination = tmp_path / "restored"
    result = WorkspaceManager.import_package(package, destination)
    assert result["review_required"] == (database_path == "state.sqlite3")
    restored = destination / "workspace" / database_path
    with zipfile.ZipFile(package) as archive:
        assert restored.read_bytes() == archive.read("project/workspace/" + database_path)
    with closing(sqlite3.connect(restored)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (version,)
        assert db.execute("SELECT local_path FROM artifacts").fetchone() == (str(raw),)


def test_owned_state_database_still_checks_schema_version_before_publish(tmp_path):
    manager = _local_workspace(tmp_path)
    database = manager.root / "state.sqlite3"
    with StateStore(database):
        pass
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    package = tmp_path / "workspace.zip"
    manager.package(package)
    destination = tmp_path / "not-published"
    with pytest.raises(ValueError, match="数据库版本"):
        WorkspaceManager.import_package(package, destination)
    assert not destination.exists()


@pytest.mark.parametrize("explicit_seed", [False, True])
def test_full_workspace_rebases_included_local_source_and_seed(tmp_path, explicit_seed):
    source_root = tmp_path / "original"
    source_path = source_root / "work" / "raw" / "item.html"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("<h1>fixture</h1>", encoding="utf-8")
    source = {"kind": "file", "local_root": "work/raw", "local_files": ["item.html"]}
    if explicit_seed:
        source["seeds"] = [source_path.as_uri()]
    path = source_root / "config.yaml"
    path.write_text(yaml.safe_dump({"project": {"name": "portable", "workspace": "work"}, "source": source}),
                    encoding="utf-8")
    manager = WorkspaceManager(load_config(path))
    package = tmp_path / "full.zip"
    manager.package(package)
    moved = tmp_path / "new project"
    WorkspaceManager.import_package(package, moved)
    source_path.rename(source_path.with_suffix(".old"))
    config = load_config(moved / "config.yaml")
    included = moved / "workspace" / "raw" / "item.html"
    assert declared_files(config) == {included.as_uri(): included}
    assert seed(config)[0].url == included.as_uri()
    assert included.read_bytes() == b"<h1>fixture</h1>"


def test_workspace_export_does_not_replace_backup_if_it_cannot_be_imported(tmp_path, monkeypatch):
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: demo, workspace: work}\nsource: {seeds: [https://example.org/]}\n",
                    encoding="utf-8")
    manager = WorkspaceManager(load_config(path))
    manager.initialize()
    target = tmp_path / "backup.zip"
    first = manager.package(target)
    previous = target.read_bytes()
    (manager.root / "raw" / "too-large.bin").write_bytes(b"x" * 5000)
    monkeypatch.setattr(workspace, "DEFAULT_ZIP_READ_LIMITS",
                        replace(workspace.DEFAULT_ZIP_READ_LIMITS, max_file_bytes=2048))
    with pytest.raises(ValueError, match="not restorable"):
        manager.package(target)
    assert target.read_bytes() == previous
    assert first["created"] == str(target)


def test_snapshot_validates_against_final_project_paths(tmp_path, monkeypatch):
    path = tmp_path / "config.yaml"
    path.write_text("project: {name: old, root: project, workspace: work}\nsource: {seeds: [https://example.org/]}\n",
                    encoding="utf-8")
    manager = WorkspaceManager(load_config(path))
    snapshot = manager.snapshot("before")
    original = path.read_text(encoding="utf-8")
    path.write_text(original.replace("old", "changed"), encoding="utf-8")
    captured = []

    def load_at(config_path, *, yaml_text=None):
        result = load_config(config_path, yaml_text=yaml_text)
        captured.append((result.path, result.root, result.project_name))
        return result

    monkeypatch.setattr(workspace, "load_config", load_at)
    manager.rollback(snapshot)
    assert captured == [(path, tmp_path / "project", "old")]
    assert "name: old" in path.read_text(encoding="utf-8")
