"""A repeated YAML setting must not silently change the job the CLI actually runs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.child_env import utf8_env


def _cli(config: Path, command: str, *extra: str) -> tuple[int, dict]:
    result = subprocess.run(
        [sys.executable, "-m", "omnicrawler", command, "-c", str(config), "--json", *extra],
        cwd=config.parent, env=utf8_env({"PYTHONPATH": str(Path(__file__).resolve().parents[3] / "src")}),
        capture_output=True, encoding="utf-8", check=False, timeout=60,
    )
    return result.returncode, json.loads(result.stdout)


def _task(tmp_path: Path, crawl: str) -> Path:
    for name in ("one", "two"):
        (tmp_path / f"{name}.html").write_text(f"<title>{name}</title>", encoding="utf-8")
    config = tmp_path / "task.yaml"
    config.write_text(
        "config_version: 5\nproject: {name: example, workspace: work}\n"
        "source: {kind: file, local_files: [one.html, two.html]}\n"
        + crawl + "http: {user_agent: Test/1.0}\nextract: {mode: html, fields: {title: title}}\n",
        encoding="utf-8",
    )
    return config


@pytest.mark.parametrize("command", ["validate", "run", "migrate"])
def test_duplicate_crawl_section_is_rejected_before_any_output(tmp_path: Path, command: str) -> None:
    config = _task(tmp_path, "crawl: {max_pages: 1}\ncrawl: {max_depth: 0}\n")
    original = config.read_bytes()
    target = tmp_path / "previous.yaml"
    target.write_bytes(b"keep previous configuration\n")
    extra = ["--output", str(target), "--force"] if command == "migrate" else []
    code, result = _cli(config, command, *extra)
    assert code == 2 and result["exit_code"] == code
    assert result["ok"] is False and result["error"]["is_retryable"] is False
    message = result["error"]["message"]
    assert "'crawl'" in message and "第 4 行第 1 列" in message and "第 5 行第 1 列" in message
    assert not (tmp_path / "work").exists()
    assert config.read_bytes() == original and target.read_bytes() == b"keep previous configuration\n"


def test_intentional_merge_override_runs_with_its_explicit_cap(tmp_path: Path) -> None:
    config = _task(tmp_path, "crawl:\n  <<: {max_pages: 2, max_depth: 0}\n  max_pages: 1\n")
    assert _cli(config, "validate")[0] == 0
    assert _cli(config, "run")[0] == 0
    rows = (tmp_path / "work/output/records.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1 and json.loads(rows[0])["data"]["title"] in {"one", "two"}
