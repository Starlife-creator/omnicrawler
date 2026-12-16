"""The offline workspace preview must not initialize a bundled runtime."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import yaml

from tools.child_env import utf8_env


def test_only_workspace_preview_skips_cold_runtime_startup(tmp_path: Path) -> None:
    # A git archive normally has no .runtime, so use a real private checkout
    # layout: the untracked directory is the condition for source-mode setup.
    checkout = tmp_path / "checkout"
    source = checkout / "src"
    original_src = Path(__file__).resolve().parents[3] / "src"
    shutil.copytree(
        original_src / "omnicrawler", source / "omnicrawler",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    runtime = checkout / ".runtime"
    runtime.mkdir()
    workspace = tmp_path / "项目"
    fixture = workspace / "work" / "inputs" / "approved.json"
    fixture.parent.mkdir(parents=True)
    fixture.write_text('[{"id":"document","amount":"29"}]', encoding="utf8")
    config = workspace / "task.yaml"
    config.write_text(yaml.safe_dump({
        "project": {"name": "owned-project", "task_id": "owned-workspace-preview", "workspace": "work"},
        "source": {"kind": "file", "local_root": "work/inputs", "local_files": [fixture.name]},
        "extract": {"mode": "json", "item_path": "$[*]"},
        "crawl": {"max_pages": 1, "max_depth": 0, "concurrency": 1},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
        "egress": {"enabled": False},
        "ai": {"mode": "disabled"},
        "plugins": {"paths": [], "enabled_market_plugins": []},
    }), encoding="utf8")

    def cli(profile: Path, *argv: object, rc: int = 0) -> subprocess.CompletedProcess[str]:
        env = utf8_env({
            "PYTHONPATH": os.pathsep.join(filter(None, (str(source), os.environ.get("PYTHONPATH")))),
            "HOME": str(profile), "USERPROFILE": str(profile), "LOCALAPPDATA": str(profile),
            "APPDATA": str(profile), "OMNICRAWL_INSTALL_ROOT": str(checkout), "OMNICRAWL_AI_PROVIDER": "disabled",
        })
        result = subprocess.run(
            [sys.executable, "-B", "-m", "omnicrawler", *map(str, argv)],
            cwd=tmp_path, env=env, capture_output=True, encoding="utf8", timeout=45,
        )
        assert result.returncode == rc, (result.stdout, result.stderr)
        return result

    normal = tmp_path / "usual-profile"
    package = tmp_path / "机密目录 示例.zip"
    # With a project-local runtime, real ordinary commands still set up the
    # cache and can produce the original owned package.
    cli(normal, "--json", "run", "-c", config)
    assert (normal / "OmniCrawler" / ".omnicrawler" / "cache").is_dir()
    cli(normal, "workspace", "package", "-c", config, "--kind", "complete", "--target", package, "--json")
    before = {
        p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (fixture, config, package)
    }
    cold = tmp_path / "never-created-profile"
    destination = tmp_path / "未创建父目录" / "preview"
    preview = cli(cold, "workspace", "--destination", destination, "preview", "--target", package, "--json")
    result = json.loads(preview.stdout)
    digest = result["package_sha256"]
    assert result["preview_only"] and digest == hashlib.sha256(before[package][0]).hexdigest()
    assert not cold.exists() and not destination.parent.exists()

    # A normal package-read failure remains path-free and has no startup
    # effects, even with debug requested. The owned filename was never created.
    missing = tmp_path / "未创建的保密文件.zip"
    fail = cli(cold, "--log-level", "DEBUG", "workspace", "preview", "--target", missing,
               "--destination", destination, rc=1)
    assert "工作区包预检失败" in fail.stderr and "Traceback" not in fail.stderr
    for path in (tmp_path, package.name, missing.name, destination.parent.name, cold.name):
        assert str(path) not in preview.stdout + preview.stderr + fail.stdout + fail.stderr
    assert not cold.exists() and not destination.parent.exists()

    # Import uses an ordinary cold runtime even when its destination happens
    # to be named 'preview'. Its existing explicit digest contract still works.
    import_profile = tmp_path / "fresh-import-profile"
    imported = cli(import_profile, "workspace", "import", "--target", package,
                   "--destination", destination, "--expected-sha256", digest, "--json")
    assert json.loads(imported.stdout)["package_sha256"] == digest
    assert (import_profile / "OmniCrawler" / ".omnicrawler" / "cache").is_dir()
    output = destination / "workspace" / "output" / "records.jsonl"
    assert [json.loads(line)["data"] for line in output.read_text(encoding="utf8").splitlines()] == [
        {"id": "document", "amount": "29"},
    ]
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before} == before
