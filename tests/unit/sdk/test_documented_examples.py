"""Execute the SDK guide against a local-file task without a network service."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

_GUIDE = Path(__file__).resolve().parents[3] / "docs" / "SDK_USAGE.md"


def _run_example(guide: str, heading: str, namespace: dict[str, Any]) -> None:
    section = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", guide, re.MULTILINE | re.DOTALL)
    assert section is not None, heading
    python = re.search(r"^```python\n(.*?)^```$", section[1], re.MULTILINE | re.DOTALL)
    assert python is not None, heading
    exec(compile(python[1], f"{_GUIDE} ({heading})", "exec"), namespace)


def test_sdk_guide_before_and_after_offline_run(tmp_path: Path, capsys) -> None:
    (tmp_path / "input.json").write_text('{"items": [{"title": "Offline example"}]}', encoding="utf-8")
    config_path = tmp_path / "task.yaml"
    workspace = tmp_path / "work"
    config_path.write_text(
        f"project: {{name: SDK example, workspace: {json.dumps(str(workspace))}}}\n"
        "source: {kind: file, local_files: [input.json]}\n"
        'extract: {mode: json, item_path: "$.items[*]", enrich: false}\n'
        "crawl: {max_pages: 1, max_depth: 0, concurrency: 1}\n"
        "outputs: {jsonl: true, csv: false, xlsx: false}\n",
        encoding="utf-8",
    )
    guide = _GUIDE.read_text(encoding="utf-8")
    namespace: dict[str, Any] = {"config_path": config_path, "workspace": workspace}

    _run_example(guide, "查询运行状态与数据统计", namespace)
    assert "任务尚未运行" in capsys.readouterr().out

    _run_example(guide, "快速入门", namespace)
    assert namespace["result"]["status"] == "succeeded"
    _run_example(guide, "查询运行状态与数据统计", namespace)
    assert "最新运行:" in capsys.readouterr().out

    attachments = workspace / "artifacts"
    attachments.mkdir(exist_ok=True)
    (attachments / "sample.txt").write_bytes(b"offline")
    _run_example(guide, "数据契约", namespace)
    output = capsys.readouterr().out
    assert "Offline example" in output
    assert "sample.txt (7 bytes)" in output

    _run_example(guide, "从 TaskSpec 直接构建", namespace)
    assert "资源估计:" in capsys.readouterr().out


def test_sdk_guide_handles_unavailable_capability_as_plan_conflict(tmp_path: Path, capsys) -> None:
    config_path = tmp_path / "browser-task.yaml"
    workspace = tmp_path / "work"
    config_path.write_text(
        "config_version: 5\n"
        f"project: {{name: SDK plan example, workspace: {json.dumps(str(workspace))}}}\n"
        'source: {kind: browser, seeds: ["https://example.invalid/"]}\n'
        "crawl: {max_pages: 1}\n",
        encoding="utf-8",
    )
    namespace: dict[str, Any] = {"config_path": config_path}

    _run_example(_GUIDE.read_text(encoding="utf-8"), "SDK 公共 API", namespace)

    assert "browser" in namespace["plan"]["capabilities"]
    assert any("browser" in conflict for conflict in namespace["plan"]["conflicts"])
    assert "计划不能运行" in capsys.readouterr().out
    sdk = namespace["sdk"]
    assert sdk.compile(config_path)["conflicts"] == []
    assert sdk.compile(config_path, capabilities=["browser"])["conflicts"] == []
