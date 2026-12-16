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


def test_workspace_import_cli_can_require_exact_previewed_package(tmp_path):
    import hashlib
    import os

    original = tmp_path / "自有项目"
    source = original / "work" / "input"
    source.mkdir(parents=True)
    fixture = source / "items.json"
    config = original / "task.yaml"
    config.write_text(yaml.safe_dump({
        "project": {"name": "owned project", "task_id": "owned-k71-cli", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_root": "work/input", "local_files": [fixture.name]},
        "extract": {"mode": "json", "item_path": "$[*]"},
        "crawl": {"max_pages": 1, "max_depth": 0, "concurrency": 1},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
        "egress": {"enabled": False},
        "ai": {"mode": "disabled"},
        "plugins": {"paths": [], "enabled_market_plugins": []},
    }), encoding="utf8")
    src = str(Path(__file__).resolve().parents[3] / "src")
    pythonpath = os.pathsep.join(filter(None, (src, os.environ.get("PYTHONPATH"))))
    env = utf8_env({
        "PYTHONPATH": pythonpath,
        "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "LOCALAPPDATA": str(tmp_path / "app"),
        "OMNICRAWL_INSTALL_ROOT": str(tmp_path), "OMNICRAWL_AI_PROVIDER": "disabled",
    })

    def cli(*args, rc=0):
        done = subprocess.run(
            [sys.executable, "-B", "-m", "omnicrawler", "--json", *map(str, args)],
            cwd=tmp_path, env=env, capture_output=True, encoding="utf8", timeout=45,
        )
        assert done.returncode == rc, (done.stdout, done.stderr)
        return json.loads(done.stdout)

    packages = [tmp_path / "已预检 甲.zip", tmp_path / "另一份 乙.zip"]
    for package, amount in zip(packages, ["29", "31"], strict=True):
        fixture.write_text(json.dumps([{"id": "0017", "amount": amount}]), encoding="utf8")
        cli("run", "-c", config)
        cli("workspace", "package", "--kind", "complete", "-c", config, "--target", package)
    original_package_bytes = [p.read_bytes() for p in packages]
    target = tmp_path / "新工作区"
    arm_a, arm_b = (
        cli("workspace", "preview", "--target", p, "--destination", target)["package_sha256"]
        for p in packages
    )
    assert [arm_a, arm_b] == [hashlib.sha256(data).hexdigest() for data in original_package_bytes]
    assert arm_a != arm_b and not target.exists()

    common = ["workspace", "import", "--target", packages[1], "--destination", target]
    refusal = cli(*common, "--expected-sha256", arm_a, rc=1)
    assert "工作区包已变化" in refusal["error"]["message"] and not target.exists()
    assert not list(target.parent.glob(".omnicrawler-import-*"))
    for malformed in ("", "0" * 63, "g" * 64):
        bad_format = cli(*common, "--expected-sha256", malformed, rc=1)
        assert "--expected-sha256" in bad_format["error"]["message"] and not target.exists()
    wrong_action = cli("workspace", "preview", "--target", packages[1], "--destination", target,
                       "--expected-sha256", arm_b, rc=1)
    assert "仅用于 workspace import" in wrong_action["error"]["message"] and not target.exists()

    restored = cli(*common, "--expected-sha256", arm_b.upper())
    assert restored["package_sha256"] == arm_b and restored["identity"] == "persisted"
    legacy_target = tmp_path / "原有无摘要导入"
    legacy = cli("workspace", "import", "--target", packages[0], "--destination", legacy_target)
    assert legacy["package_sha256"] == arm_a and legacy["identity"] == "persisted"
    for root, want in ((target, "31"), (legacy_target, "29")):
        meta = yaml.safe_load((root / "config.yaml").read_text(encoding="utf8"))
        assert meta["project"]["task_id"] == "owned-k71-cli"
        delivery = root / "workspace" / "output" / "records.jsonl"
        assert [json.loads(line)["data"] for line in delivery.read_text(encoding="utf8").splitlines()] == [
            {"id": "0017", "amount": want},
        ]
    assert [p.read_bytes() for p in packages] == original_package_bytes
