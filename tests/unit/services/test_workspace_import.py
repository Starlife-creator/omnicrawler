import hashlib
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnicrawler.commands.workspace import execute
from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.services import workspace_import
from omnicrawler.services.workspace import WorkspaceManager
from omnicrawler.state import StateStore


def _package(tmp_path):
    config = tmp_path / "任务.yaml"
    config.write_text("project: {name: movable, task_id: stable, workspace: work}\n"
                      "source: {seeds: [https://example.org]}\n", encoding="utf8")
    manager = WorkspaceManager(load_config(config))
    manager.initialize()
    artifact = manager.root / "attachments" / "证据 文件.txt"
    payload = b"verified artifact"
    artifact.write_bytes(payload)
    (manager.root / "output" / "historic.csv").write_text("id,price\n1,0\n")
    with StateStore(manager.root / "state.sqlite3") as state:
        run = state.start_run("movable", str(config), task_id="stable")
        state.save_artifact(run, FetchResult(CrawlRequest("https://example.org"), "https://example.org", 200,
                                           {"content-type": "text/plain"}, payload, 0.01), artifact)
        state.finish_run(run, "succeeded", {})
    package = tmp_path / "工作区 包.zip"
    manager.package(package, kind="complete")
    return manager, package, run


def test_chinese_spaced_relocation_keeps_task_and_verified_artifact(tmp_path):
    manager, package, run = _package(tmp_path)
    original_db = (manager.root / "state.sqlite3").read_bytes()
    destination = tmp_path / "新 工作区"
    preview = execute("", "preview", target=str(package), destination=str(destination))
    assert preview["review_required"] and not destination.exists()
    result = execute("", "import", target=str(package), destination=str(destination),
                     expected_sha256=preview["package_sha256"])
    assert result["package_sha256"] == preview["package_sha256"]
    for key, value in {
        "purpose": "personal_restore_only", "signature": "not_verified", "rerun": "not_verified",
    }.items():
        assert result[key] == preview[key] == value
    assert not result["review_required"] and result["exports_included"]
    config = load_config(destination / "config.yaml")
    assert config.workspace == destination / "workspace"
    assert config.section("project")["task_id"] == "stable"
    with StateStore(config.workspace / "state.sqlite3") as state:
        row = state.rows("SELECT local_path,sha256 FROM artifacts WHERE run_id=?", (run,))[0]
        artifact = Path(row["local_path"])
        assert artifact.is_relative_to(config.workspace)
        assert hashlib.sha256(artifact.read_bytes()).hexdigest() == row["sha256"]
        assert state.rows("SELECT task_key FROM run_identities WHERE run_id=?", (run,))[0]["task_key"] == "id:stable"
    assert (config.workspace / "output/historic.csv").is_file()
    assert WorkspaceManager(config).health()["ok"]
    assert (manager.root / "state.sqlite3").read_bytes() == original_db
    with pytest.raises(FileExistsError):
        WorkspaceManager.import_package(package, destination)


@pytest.mark.parametrize("member_suffix", ["证据 文件.txt", "historic.csv"])
def test_tampered_package_does_not_publish_partial_workspace(tmp_path, member_suffix):
    _, package, _ = _package(tmp_path)
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(package) as source, zipfile.ZipFile(bad, "w") as archive:
        for name in source.namelist():
            archive.writestr(name, b"tampered" if name.endswith(member_suffix) else source.read(name))
    destination = tmp_path / "never-published"
    with pytest.raises(ValueError, match="哈希校验"):
        WorkspaceManager.import_package(bad, destination)
    assert not destination.exists()
    assert not list(tmp_path.glob(".omnicrawler-import-*"))


def test_db_file_disagreement_rejects_import_even_with_valid_zip_hashes(tmp_path):
    manager, package, _ = _package(tmp_path)
    (manager.root / "attachments/证据 文件.txt").write_bytes(b"changed-after-observation")
    manager.package(package, kind="complete")
    destination = tmp_path / "invalid"
    with pytest.raises(ValueError, match="数据库引用"):
        WorkspaceManager.import_package(package, destination)
    assert not destination.exists()


def test_disk_shortage_and_changed_package_do_not_publish(tmp_path, monkeypatch):
    _, package, _ = _package(tmp_path)
    destination = tmp_path / "not-created"
    with pytest.raises(ValueError, match="包已变化"):
        WorkspaceManager.import_package(package, destination, expected_sha256="0" * 64)
    monkeypatch.setattr(workspace_import.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(OSError, match="磁盘空间不足"):
        WorkspaceManager.import_package(package, destination)
    assert not destination.exists()


def test_missing_archived_reference_is_visible_and_rebound_away_from_old_files(tmp_path):
    manager, package, run = _package(tmp_path)
    (manager.root / "attachments/证据 文件.txt").unlink()
    manager.package(package, kind="complete")
    destination = tmp_path / "needs-review"
    result = WorkspaceManager.import_package(package, destination)
    assert result["review_required"]
    assert result["unresolved_references"][0]["reason"] == "referenced_file_not_in_package"
    with StateStore(destination / "workspace/state.sqlite3") as state:
        row = state.rows("SELECT local_path FROM artifacts WHERE run_id=?", (run,))[0]
        assert Path(row["local_path"]).is_relative_to(destination)
    report = json.loads((destination / "workspace/relocation.json").read_text(encoding="utf8"))
    assert report["package_sha256"] == result["package_sha256"]


def test_relative_config_files_are_rebound_and_external_files_need_review(tmp_path):
    manager, package, _ = _package(tmp_path)
    query = manager.root / "raw/query.txt"
    query.write_text("local query")
    with manager.config.path.open("a", encoding="utf8") as stream:
        stream.write("download: {output_dir: work/attachments}\n")
    manager = WorkspaceManager(load_config(manager.config.path))
    manager.package(package, kind="complete")
    destination = tmp_path / "relative"
    result = WorkspaceManager.import_package(package, destination)
    assert not result["review_required"]
    config = load_config(destination / "config.yaml")
    assert config.resolve(config.section("download")["output_dir"]) == config.workspace / "attachments"


def test_declared_plugin_paths_relocate_without_loading_plugin_code(tmp_path):
    import yaml
    manager, package, _ = _package(tmp_path)
    source = manager.root / "raw/plugin fixture.txt"
    source.write_text("plugin input", encoding="utf8")
    raw = yaml.safe_load(manager.config.path.read_text(encoding="utf8"))
    raw["custom_plugin"] = {"inputs": [str(source)], "output": str(manager.root / "output/plugin"),
                            "external": "C:/outside/private.txt", "url": "https://example.test/file.txt"}
    raw["plugins"] = {"workspace_paths": [
        {"pointer": "/custom_plugin/inputs/0", "kind": "file"},
        {"pointer": "/custom_plugin/output", "kind": "directory"},
        {"pointer": "/custom_plugin/external", "kind": "file"},
    ]}
    manager.config.path.write_text(yaml.safe_dump(raw), encoding="utf8")
    manager = WorkspaceManager(load_config(manager.config.path))
    manager.package(package, kind="complete")
    destination = tmp_path / "plugin relocation"
    report = WorkspaceManager.import_package(package, destination)
    config = load_config(destination / "config.yaml")
    settings = config.section("custom_plugin")
    assert config.resolve(settings["inputs"][0]).is_relative_to(config.workspace)
    assert config.resolve(settings["inputs"][0]).read_text(encoding="utf8") == "plugin input"
    assert config.resolve(settings["output"]) == config.workspace / "output/plugin"
    assert settings["url"] == raw["custom_plugin"]["url"]
    assert settings["external"] == raw["custom_plugin"]["external"]
    assert report["review_required"]
    assert {"config_field": "/custom_plugin/external", "reason": "external_or_unknown_origin"} in report["unresolved_references"]


@pytest.mark.parametrize("declaration", [
    {"pointer": "/project/root", "kind": "directory"},
    {"pointer": "/plugins/workspace_paths", "kind": "file"},
    {"pointer": "/custom_plugin/inputs/00", "kind": "file"},
    {"pointer": "/custom_plugin/inputs/9", "kind": "file"},
    {"pointer": "/custom_plugin/missing", "kind": "file"},
    {"pointer": "/custom_plugin/inputs", "kind": "file"},
    {"pointer": "/custom_plugin/~2", "kind": "file"},
    {"pointer": "/custom_plugin/inputs/0", "kind": []},
])
def test_invalid_plugin_path_declarations_fail_closed(declaration):
    from omnicrawler.core.workspace_paths import declared_paths
    raw = {"project": {"root": "."}, "custom_plugin": {"inputs": ["work/input"]},
           "plugins": {"workspace_paths": [declaration]}}
    with pytest.raises(ValueError, match="workspace_paths"):
        declared_paths(raw)


def test_pointer_escaping_and_duplicate_bounds():
    from omnicrawler.core.workspace_paths import declared_paths
    item = {"pointer": "/custom_plugin/a~1b~0c", "kind": "file"}
    plugins = {"workspace_paths": [item]}
    custom = {"a/b~c": "work/raw.txt"}
    raw = {"custom_plugin": custom, "plugins": plugins}
    node, key, _, _ = declared_paths(raw)[0]
    assert node is custom and key == "a/b~c"
    plugins["workspace_paths"] = [item, item]
    with pytest.raises(ValueError, match="重复"):
        declared_paths(raw)
    plugins["workspace_paths"] = [item] * 129
    with pytest.raises(ValueError, match="128"):
        declared_paths(raw)


def test_workspace_preview_checks_stage_space_without_copying_or_opening_state(tmp_path, monkeypatch):
    manager, package, _ = _package(tmp_path)
    destination = tmp_path / "missing" / "new"
    with zipfile.ZipFile(package) as archive:
        size = sum(i.file_size for i in archive.infolist() if i.filename != "omnicrawler-package.json")
    minimum = size + package.stat().st_size

    def unexpected(*args, **kwargs):
        pytest.fail("preview must not import, copy, open SQLite or stage files")

    monkeypatch.setattr(workspace_import, "import_package", unexpected)
    monkeypatch.setattr(workspace_import, "copy_zip_member", unexpected)
    monkeypatch.setattr(workspace_import.shutil, "copyfile", unexpected)
    monkeypatch.setattr(workspace_import.sqlite3, "connect", unexpected)
    monkeypatch.setattr(workspace_import.tempfile, "TemporaryDirectory", unexpected)
    monkeypatch.setattr(workspace_import.shutil, "disk_usage", lambda path: SimpleNamespace(free=minimum - 1))
    report = execute("", "preview", target=str(package), destination=str(destination))
    assert report["minimum_stage_bytes"] == minimum and report["space"] == "insufficient"
    assert report["config_reference_issues"] == {} and report["exports_included"]
    assert report["database_references"] == "not_checked"
    assert report["review_required"] and not destination.parent.exists()
    assert execute("", "preview", target=str(package), destination=str(manager.root))["destination"] == "occupied"
    assert execute("", "preview", target=str(package), destination=str(package / "new"))["destination"] == "invalid_parent"
    monkeypatch.setattr(workspace_import.shutil, "disk_usage", lambda path: SimpleNamespace(free=minimum))
    assert execute("", "preview", target=str(package), destination=str(destination))["space"] == "minimum_available"

    def unavailable(path):
        raise OSError("disk usage unavailable")

    monkeypatch.setattr(workspace_import.shutil, "disk_usage", unavailable)
    report = execute("", "preview", target=str(package), destination=str(destination))
    assert report["space"] == "unknown" and report["review_required"] and not destination.parent.exists()


@pytest.mark.parametrize("problem", ["config_only", "different_bytes", "metadata_budget", "invalid_zip"])
def test_workspace_preview_rejects_incomplete_unverified_or_over_budget_package(tmp_path, monkeypatch, problem):
    from dataclasses import replace

    manager, package, _ = _package(tmp_path)
    if problem == "config_only":
        manager.package(package, kind="config")
    elif problem == "different_bytes":
        updated = tmp_path / "changed.zip"
        with zipfile.ZipFile(package) as source, zipfile.ZipFile(updated, "w") as archive:
            for name in source.namelist():
                archive.writestr(name, b"updated" if name.endswith("historic.csv") else source.read(name))
        package = updated
    elif problem == "metadata_budget":
        limits = replace(workspace_import.DEFAULT_ZIP_READ_LIMITS, max_manifest_bytes=40)
        monkeypatch.setattr(workspace_import, "DEFAULT_ZIP_READ_LIMITS", limits)
    else:
        package.write_bytes(b"not a workspace")
    destination = tmp_path / "never" / "created"
    with pytest.raises(ValueError, match="工作区包") as exc:
        execute("", "preview", target=str(package), destination=str(destination))
    assert "historic.csv" not in str(exc.value) and "工作区 包.zip" not in str(exc.value)
    assert not destination.parent.exists()


@pytest.mark.parametrize("source", ["bad_yaml", "duplicate", "changed_during_preview", "bad_metadata"])
def test_workspace_preview_not_a_success_for_unreadable_or_changing_input(tmp_path, monkeypatch, source):
    manager, package, _ = _package(tmp_path)
    if source in {"duplicate", "bad_yaml"}:
        suffix = "private-input-name: first\nprivate-input-name: second\n" if source == "duplicate" else "private-input-name: [\n"
        with manager.config.path.open("a", encoding="utf8") as stream:
            stream.write(suffix)
        manager.package(package)
    elif source == "bad_metadata":
        updated = tmp_path / "bad-metadata.zip"
        with zipfile.ZipFile(package) as original, zipfile.ZipFile(updated, "w") as archive:
            for name in original.namelist():
                data = original.read(name)
                if name == "omnicrawler-package.json":
                    data = json.dumps({**json.loads(data), "exports_included": "false"}).encode()
                archive.writestr(name, data)
        package = updated
    else:
        original_preview = workspace_import._verified_preview

        def during_read(*args):
            result = original_preview(*args)
            with package.open("ab") as writer:
                writer.write(b"new bytes")
            return result

        monkeypatch.setattr(workspace_import, "_verified_preview", during_read)
    destination = tmp_path / "empty" / "new"
    with pytest.raises(ValueError, match="工作区包") as exc:
        execute("", "preview", target=str(package), destination=str(destination))
    assert "private-input-name" not in str(exc.value) and not destination.parent.exists()


def _rewrite_package_manifest(tmp_path, package, mutate):
    changed = tmp_path / "changed-platform.zip"
    with zipfile.ZipFile(package) as source, zipfile.ZipFile(changed, "w") as archive:
        for info in source.infolist():
            payload = source.read(info.filename)
            if info.filename == "omnicrawler-package.json":
                manifest = json.loads(payload)
                mutate(manifest)
                payload = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
            archive.writestr(info, payload)
    return changed


def test_workspace_package_platform_marks_compatible_and_refuses_foreign_system(tmp_path):
    _manager, package, _run = _package(tmp_path)
    destination = tmp_path / "receiver" / "new"
    preview = workspace_import.preview_package(package, destination)
    assert preview["platform"] == "compatible"
    foreign = _rewrite_package_manifest(tmp_path, package, lambda manifest: manifest["platform"].update(system="foreign-os"))
    report = workspace_import.preview_package(foreign, destination)
    assert report["platform"] == "mismatch" and report["review_required"] and not destination.exists()
    with pytest.raises(ValueError, match="平台不匹配"):
        workspace_import.import_package(foreign, destination)
    assert not destination.exists()


def test_workspace_package_without_platform_metadata_stays_not_checked(tmp_path):
    _manager, package, _run = _package(tmp_path)
    legacy = _rewrite_package_manifest(tmp_path, package, lambda manifest: manifest.pop("platform", None))
    report = workspace_import.preview_package(legacy, tmp_path / "legacy-new")
    assert report["platform"] == "not_checked" and report["review_required"]


def test_import_rebinds_packaged_pdf_workbench_paths(tmp_path):
    import yaml

    manager, _package_path, _run = _package(tmp_path)
    pdf = manager.root / "pdf"
    pdf.mkdir(parents=True)
    project = pdf / "project.yaml"
    project.write_text(yaml.safe_dump({
        "input_dir": str(manager.root / "artifacts/pdf"),
        "work_dir": str(pdf / "work"),
        "output_dir": str(manager.root / "output/pdf"),
        "database": str(pdf / "work/pipeline.sqlite3"),
        "normalization": {"entity_master_csv": str(pdf / "templates/pdf/entity_master.csv")},
        "parser": {"workers": 1},
        "description": str(pdf / "keep-this-literal"),
    }), encoding="utf8")
    (pdf / "templates/pdf").mkdir(parents=True)
    (pdf / "templates/pdf/entity_master.csv").write_text("standard_name,aliases\nAcme,ACME Corp\n", encoding="utf8")
    template_base = pdf / "project.yaml.template-base.json"
    template_base.write_text(json.dumps({
        "version": 1, "sha256": "0" * 64, "path": str(pdf / "project.yaml.template-base.yaml"),
    }), encoding="utf8")
    package = tmp_path / "pdf-workspace.zip"
    manager.package(package, kind="complete")
    destination = tmp_path / "新 工作区"
    preview = workspace_import.preview_package(package, destination)
    assert not preview["config_reference_issues"] and not destination.exists()
    result = workspace_import.import_package(package, destination, expected_sha256=preview["package_sha256"])
    assert not result["review_required"] and destination.is_dir()
    workspace = load_config(destination / "config.yaml").workspace
    moved = yaml.safe_load((workspace / "pdf/project.yaml").read_text(encoding="utf8"))
    assert moved["input_dir"] == str(workspace / "artifacts/pdf")
    assert moved["work_dir"] == str(workspace / "pdf/work")
    assert moved["description"] == str(pdf / "keep-this-literal")
    assert moved["output_dir"] == str(workspace / "output/pdf")
    assert moved["database"] == str(workspace / "pdf/work/pipeline.sqlite3")
    assert moved["normalization"]["entity_master_csv"] == str(workspace / "pdf/templates/pdf/entity_master.csv")
    metadata = json.loads((workspace / "pdf/project.yaml.template-base.json").read_text(encoding="utf8"))
    assert metadata["path"] == str(workspace / "pdf/project.yaml.template-base.yaml")

def test_pdf_workbench_external_paths_are_reported_and_preserved(tmp_path):
    import yaml

    manager, _package_path, _run = _package(tmp_path)
    pdf = manager.root / "pdf"
    pdf.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    external_dir = outside / "pdfs"
    external_dir.mkdir()
    external_entity = outside / "entity_master.csv"
    external_entity.write_text("standard_name,aliases\nAcme,ACME Corp\n", encoding="utf8")
    project = pdf / "project.yaml"
    project.write_text(yaml.safe_dump({
        "input_dir": str(external_dir),
        "work_dir": str(pdf / "work"),
        "output_dir": str(manager.root / "output/pdf"),
        "database": str(pdf / "work/pipeline.sqlite3"),
        "normalization": {"entity_master_csv": str(external_entity)},
    }), encoding="utf8")
    package = tmp_path / "pdf-external.zip"
    manager.package(package, kind="complete")
    destination = tmp_path / "new"
    preview = workspace_import.preview_package(package, destination)
    assert preview["config_reference_issues"].get("external_or_unknown_origin", 0) >= 2
    assert not destination.exists()
    result = workspace_import.import_package(package, destination, expected_sha256=preview["package_sha256"])
    assert result["review_required"] is True
    reasons = {(item.get("config_field"), item.get("reason")) for item in result["unresolved_references"]}
    assert ("pdf.project.yaml:input_dir", "external_or_unknown_origin") in reasons
    assert ("pdf.project.yaml:normalization.entity_master_csv", "external_or_unknown_origin") in reasons
    moved = yaml.safe_load((destination / "workspace/pdf/project.yaml").read_text(encoding="utf8"))
    assert moved["input_dir"] == str(external_dir)
    assert moved["normalization"]["entity_master_csv"] == str(external_entity)
