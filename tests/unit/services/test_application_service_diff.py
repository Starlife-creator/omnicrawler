from __future__ import annotations

from pathlib import Path

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan, diff_plans
from omnicrawler.pipeline_ops.task_ir import TaskIR
from omnicrawler.services.application_service import ApplicationService


def test_application_diff_preserves_structured_paths_from_compiler(tmp_path: Path) -> None:
    before = {
        "source": {"seeds": ["https://example.com"]},
        "outputs": {
            "a.b": 1, "a": {"b": 1}, "list[0]": 1, "list": [1],
            "password": "synthetic-before", "removed": "old",
        },
    }
    after = {
        "source": {"seeds": ["https://example.com"]},
        "outputs": {
            "a.b": 2, "a": {"b": 2}, "list[0]": 2, "list": [2],
            "password": "synthetic-after", "added": "new",
        },
    }
    before_path, after_path = tmp_path / "before.yaml", tmp_path / "after.yaml"
    before_path.write_text(yaml.safe_dump(before), encoding="utf-8")
    after_path.write_text(yaml.safe_dump(after), encoding="utf-8")

    result = ApplicationService(before_path).diff(after_path)
    expected = diff_plans(
        compile_task_plan(TaskIR.from_config(load_config(before_path).raw)),
        compile_task_plan(TaskIR.from_config(load_config(after_path).raw)),
    )
    assert result["changes"] == expected

    rows = [change for change in result["changes"] if change["path_segments"][:2] == ["config", "outputs"]]
    by_segments = {tuple(change["path_segments"]): change for change in rows}
    assert {key[2:] for key in by_segments} == {
        ("a.b",), ("a", "b"), ("list[0]",), ("list", 0),
        ("password",), ("added",), ("removed",),
    }
    assert by_segments[("config", "outputs", "a.b")]["path"] == \
        by_segments[("config", "outputs", "a", "b")]["path"]
    assert by_segments[("config", "outputs", "list[0]")]["path"] == \
        by_segments[("config", "outputs", "list", 0)]["path"]
    assert by_segments[("config", "outputs", "added")]["before_present"] is False
    assert by_segments[("config", "outputs", "removed")]["after_present"] is False
    assert by_segments[("config", "outputs", "password")]["before"] == "<redacted>"
    assert by_segments[("config", "outputs", "password")]["after"] == "<redacted>"
    assert "synthetic-before" not in repr(result) and "synthetic-after" not in repr(result)
