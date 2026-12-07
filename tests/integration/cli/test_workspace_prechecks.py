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
