"""Check workspace readiness through the commands a new local-task user runs."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.pipeline_ops.preflight import run_preflight
from omnicrawler.services.doctor import run_doctor
from omnicrawler.services.getting_started import create_starter
from tools.child_env import utf8_env


@pytest.mark.parametrize("command", ["doctor", "preflight"])
@pytest.mark.parametrize("shape", ["file", "file-as-ancestor", "new-directory"])
def test_prechecks_target_workspace_not_the_writable_config_directory(tmp_path, command, shape):
    config = create_starter(tmp_path / "configs")
    contents = yaml.safe_load(config.read_text(encoding="utf-8"))
    data_disk = tmp_path / "任务 文件"
    data_disk.mkdir()
    occupied = data_disk / "notes"
    occupied.write_bytes(b"keep this document\n")
    workspaces = {
        "file": occupied,
        "file-as-ancestor": occupied / "missing" / "run",
        "new-directory": data_disk / "new" / "nested",
    }
    contents["project"]["workspace"] = str(workspaces[shape])
    contents["resources"] = {"minimum_free_disk_bytes": 0}
    config.write_text(yaml.safe_dump(contents, allow_unicode=True), encoding="utf-8")
    ready = shape == "new-directory"
    src = Path(__file__).resolve().parents[3] / "src"
    env = utf8_env({
        "PYTHONPATH": str(src),
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "LOCALAPPDATA": str(tmp_path / "app"),
        "OMNICRAWL_AI_PROVIDER": "disabled",
    })
    completed = subprocess.run(
        [sys.executable, "-m", "omnicrawler", command, "--json", "-c", str(config)],
        cwd=tmp_path, env=env, encoding="utf-8", capture_output=True, timeout=45,
    )
    assert completed.returncode == (0 if ready else 1), (completed.stdout, completed.stderr)
    report = json.loads(completed.stdout)
    assert report["ok"] is ready
    if command == "doctor":
        assert report["workspace_writable"] is ready
        if ready:
            assert isinstance(report["disk_free_gb"], (int, float))
        else:
            assert report["disk_free_gb"] is None
            assert any("project.workspace" in message for message in report["errors"])
    else:
        checks = {item["code"]: item for item in report["checks"]}
        assert checks["workspace_directory"]["status"] == ("ok" if ready else "error")
        assert checks["disk_space"]["status"] == ("ok" if ready else "warning")
        if not ready:
            assert checks["workspace_directory"]["fix"]["action"] == "open_config"
    assert list(data_disk.iterdir()) == [occupied]
    assert occupied.read_bytes() == b"keep this document\n"


def test_unknown_free_space_is_a_warning_not_successful_measurement(tmp_path, monkeypatch):
    config = load_config(create_starter(tmp_path))
    config.workspace.mkdir(exist_ok=True)
    disk_usage = shutil.disk_usage

    def unavailable_only_at_workspace(path):
        if Path(path) == config.workspace:
            raise OSError("unavailable")
        return disk_usage(path)

    monkeypatch.setattr(shutil, "disk_usage", unavailable_only_at_workspace)
    monkeypatch.setenv("OMNICRAWL_AI_PROVIDER", "disabled")
    doctor = run_doctor(config, probe_ai=False)
    assert doctor["workspace_writable"] is True and doctor["disk_free_gb"] is None
    assert any("可用空间" in detail for detail in doctor["warnings"])
    preflight = run_preflight(config)
    assert preflight["ok"] is True
    disk_check = next(row for row in preflight["checks"] if row["code"] == "disk_space")
    assert disk_check["status"] == "warning" and "无法核实" in disk_check["message"]


@pytest.mark.parametrize("engine,provider,selected,other", [
    ("playwright", "selenium-firefox", "Selenium", "Playwright"),
    ("selenium", "playwright-firefox", "Playwright", "Selenium"),
])
def test_preflight_cli_uses_resolved_provider_without_launching_either_engine(tmp_path, engine, provider, selected, other):
    task = tmp_path / "browser.yaml"
    task.write_text(yaml.safe_dump({
        "project": {"name": "local-preflight", "workspace": str(tmp_path / "work")},
        "source": {"kind": "browser", "seeds": ["http://127.0.0.1:1/"]},
        "browser": {"engine": engine, "provider_id": provider},
        "resources": {"minimum_free_disk_bytes": 0},
    }), encoding="utf-8")
    # Discovered package != launched engine. Importing either stub is a failure.
    for module in ("playwright", "selenium"):
        (tmp_path / f"{module}.py").write_text('raise AssertionError("preflight must not import browser SDKs")\n')
    env = utf8_env({
        "PYTHONPATH": str(Path(__file__).resolve().parents[3] / "src"),
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "LOCALAPPDATA": str(tmp_path / "app"),
        "OMNICRAWL_AI_PROVIDER": "disabled",
    })
    completed = subprocess.run(
        [sys.executable, "-m", "omnicrawler", "preflight", "--json", "-c", str(task)],
        cwd=tmp_path, env=env, encoding="utf-8", capture_output=True, timeout=45,
    )
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    report = json.loads(completed.stdout)
    checks = {item["code"]: item for item in report["checks"]}
    assert report["ok"] and checks[f"dependency_{selected}"]["status"] == "ok"
    assert f"dependency_{other}" not in checks and "browser_chromium_asset" not in checks
    assert not (tmp_path / "work").exists()


def test_workspace_preview_cli_after_source_moves_is_read_only_and_path_free(tmp_path):
    from omnicrawler.services.workspace import WorkspaceManager

    source = tmp_path / "源机 资料"
    included = source / "work" / "raw" / "站点 清单.txt"
    included.parent.mkdir(parents=True)
    included.write_text("local sample", encoding="utf-8")
    external = source / "私有输入.txt"
    external.write_text("outside workspace", encoding="utf-8")
    task = source / "任务.yaml"
    task.write_text(yaml.safe_dump({
        "project": {"name": "private-project-name", "task_id": "old-task-reference", "workspace": "work"},
        "source": {"kind": "file", "local_root": "work/raw", "local_files": [included.name],
                   "seeds": [included.as_uri()]},
        "private_pointer": {"input": str(external), "missing": "work/output/not-in-full.csv"},
        "plugins": {"workspace_paths": [{"pointer": "/private_pointer/input", "kind": "file"},
                                        {"pointer": "/private_pointer/missing", "kind": "file"}]},
    }, allow_unicode=True), encoding="utf-8")
    package = tmp_path / "个人迁移 包.zip"
    created = WorkspaceManager(load_config(task)).package(package)
    source.rename(tmp_path / "原路径已不可用")
    destination = tmp_path / "未创建父目录" / "新项目"
    env = utf8_env({
        "PYTHONPATH": str(Path(__file__).resolve().parents[3] / "src"),
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "LOCALAPPDATA": str(tmp_path / "app"),
        "OMNICRAWL_INSTALL_ROOT": str(tmp_path), "OMNICRAWL_AI_PROVIDER": "disabled",
    })

    def snapshot():
        return {p.relative_to(tmp_path): p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}

    before = snapshot()
    result = subprocess.run(
        [sys.executable, "-B", "-m", "omnicrawler", "--json", "workspace", "preview",
         "--target", str(package), "--destination", str(destination)],
        cwd=tmp_path, env=env, capture_output=True, encoding="utf-8", timeout=45,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    report = json.loads(result.stdout)
    assert report["package_sha256"] == created["sha256"] and report["preview_only"]
    assert report["purpose"] == "personal_restore_only" and report["identity"] == "persisted"
    assert report["credentials"] == "original_references_preserved"
    assert report["config_reference_issues"] == {"external_or_unknown_origin": 1, "referenced_file_not_in_package": 1}
    assert report["destination"] == "new" and report["review_required"]
    assert report["rerun"] == "not_verified" and report["signature"] == "not_verified"
    assert report["database_references"] == "not_checked" and "imported" not in report
    for part in (str(tmp_path), "源机", "private_pointer", "私有输入", "站点 清单", "old-task-reference",
                 "private-project-name", "not-in-full.csv"):
        assert part not in json.dumps(report, ensure_ascii=False) + result.stderr
    assert snapshot() == before
