from dataclasses import replace

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.services import workspace
from omnicrawler.services.workspace import WorkspaceManager
from omnicrawler.sources.local_files import declared_files, seed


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
