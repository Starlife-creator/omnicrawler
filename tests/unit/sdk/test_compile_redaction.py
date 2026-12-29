"""SDK plan output uses the same secret redaction as the CLI."""
from __future__ import annotations

import json

from omnicrawler import sdk


def test_sdk_compile_redacts_sensitive_config_values(tmp_path) -> None:
    config = tmp_path / "task.yaml"
    config.write_text(
        "project: {name: redaction, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org/list]}\n"
        "outputs: {password: SDK-PLAN-SECRET-42}\n",
        encoding="utf-8",
    )
    plan = sdk.compile(config)
    assert plan["config"]["outputs"]["password"] == "<redacted>"
    assert "SDK-PLAN-SECRET-42" not in json.dumps(plan)
