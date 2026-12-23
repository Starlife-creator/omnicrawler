"""C-#16：``pipeline_ops.plan_compiler`` 计划编译 / 冲突 / 估计 / 哈希 / 差异直接单测。"""
from __future__ import annotations

import json
from dataclasses import replace

import pytest

from omnicrawler.pipeline_ops.plan_compiler import (
    _redact_for_hash,
    compile_task_plan,
    diff_plans,
)
from omnicrawler.pipeline_ops.task_ir import TaskIR


def _ir(**overrides: object) -> TaskIR:
    base: dict[str, object] = {
        "source": {"seeds": ["https://example.com/a"]},
        "scope": {"max_pages": 5},
        "capabilities": [],
    }
    base.update(overrides)
    return TaskIR.from_mapping(base)


def test_compile_plan_baseline_hash_estimates_and_permissions() -> None:
    plan = compile_task_plan(_ir())
    assert plan.plan_version == 1
    assert len(plan.plan_hash) == 64
    assert plan.estimates["maximum_pages"] == 5
    assert plan.permissions["network_domains"] == ["example.com"]
    assert "个入口" in plan.explanation[0]
    assert plan.conflicts == ()


def test_non_string_seed_rejected() -> None:
    with pytest.raises(ValueError, match="种子元素必须是字符串"):
        compile_task_plan(_ir(source={"seeds": [{"url": "https://example.com"}]}))


def test_empty_seed_reports_conflict() -> None:
    plan = compile_task_plan(_ir(source={"seeds": []}))
    assert any("数据源入口" in conflict for conflict in plan.conflicts)
    assert any("冲突" in warning for warning in plan.warnings)


def test_missing_capability_reports_conflict() -> None:
    plan = compile_task_plan(_ir(capabilities=["browser"]), available_capabilities={"rest"})
    assert any("缺少运行能力: browser" in conflict for conflict in plan.conflicts)


def test_egress_domain_conflict_reported() -> None:
    # 种子域名不在 allowed_domains 白名单内应报冲突（passthrough 经 to_config 合并回 config）。
    ir = TaskIR.from_mapping({
        "source": {"seeds": ["https://example.com/a"]},
        "scope": {"max_pages": 3},
        "capabilities": [],
        "extensions": {"config_passthrough": {"egress": {"allowed_domains": ["other.com"]}}},
    })
    plan = compile_task_plan(ir)
    assert any("egress.allowed_domains冲突" in conflict for conflict in plan.conflicts)


def test_diff_plans_records_changed_fields() -> None:
    before = compile_task_plan(_ir())
    after = compile_task_plan(_ir(scope={"max_pages": 12}))
    changes = diff_plans(before, after)
    assert any(change["path"].endswith("estimates.maximum_pages") for change in changes)


def test_diff_paths_disambiguate_literal_keys_from_nested_paths() -> None:
    base = compile_task_plan(_ir())
    before_config = {
        "a.b": 1, "a": {"b": 1}, "list[0]": 1, "list": [1],
        "password": "before-secret", "removed": "old",
    }
    after_config = {
        "a.b": 2, "a": {"b": 2}, "list[0]": 2, "list": [2],
        "password": "after-secret", "added": "new",
    }
    changes = diff_plans(replace(base, config=before_config), replace(base, config=after_config))
    by_segments = {tuple(change["path_segments"]): change for change in changes}

    assert set(by_segments) == {
        ("config", "a.b"), ("config", "a", "b"),
        ("config", "list[0]"), ("config", "list", 0),
        ("config", "password"), ("config", "added"), ("config", "removed"),
    }
    config_changes = [change for change in changes if change["path_segments"][0] == "config"]
    assert len({change["path"] for change in config_changes}) < len(config_changes)
    assert [(by_segments[key]["before"], by_segments[key]["after"]) for key in (
        ("config", "a.b"), ("config", "a", "b"),
        ("config", "list[0]"), ("config", "list", 0),
    )] == [(1, 2)] * 4
    assert by_segments[("config", "added")]["before_present"] is False
    assert by_segments[("config", "added")]["after_present"] is True
    assert by_segments[("config", "removed")]["before_present"] is True
    assert by_segments[("config", "removed")]["after_present"] is False
    assert by_segments[("config", "password")]["before"] == "<redacted>"
    assert by_segments[("config", "password")]["after"] == "<redacted>"
    assert "before-secret" not in repr(changes) and "after-secret" not in repr(changes)


def test_redact_for_hash_masks_sensitive_keys_recursively() -> None:
    redacted = _redact_for_hash({
        "auth": {"password": "secret", "token": "x", "plain": "ok"},
        "items": [{"api_key": "k", "name": "n"}],
    })
    assert redacted["auth"]["password"] == "<redacted>"
    assert redacted["auth"]["token"] == "<redacted>"
    assert redacted["auth"]["plain"] == "ok"
    assert redacted["items"][0]["api_key"] == "<redacted>"
    assert redacted["items"][0]["name"] == "n"



def test_field_freshness_only_changes_its_projection_node() -> None:
    before = compile_task_plan(_ir(fields={
        "title": {"selector": "h1", "freshness_seconds": 3600},
        "price": {"selector": ".price", "freshness_seconds": 60},
    }))
    after = compile_task_plan(_ir(fields={
        "title": {"selector": "h1", "freshness_seconds": 3600},
        "price": {"selector": ".price", "freshness_seconds": 600},
    }))
    before_nodes = {node["id"]: node for node in before.nodes}
    after_nodes = {node["id"]: node for node in after.nodes}
    assert {nid for nid in before_nodes if before_nodes[nid] != after_nodes.get(nid)} == {"project:price"}
    assert before_nodes["project:price"]["freshness_seconds"] == 60
    assert after_nodes["project:price"]["freshness_seconds"] == 600
    assert before_nodes["project:title"] == after_nodes["project:title"]
    assert before.plan_hash != after.plan_hash
    node_index = [node["id"] for node in before.nodes].index("project:price")
    node_changes = [change for change in diff_plans(before, after)
                    if change["path_segments"][:1] == ["nodes"]]
    assert node_changes
    assert {tuple(change["path_segments"][:2]) for change in node_changes} == {("nodes", node_index)}
    assert all(list(change["path_segments"][2:]) == ["freshness_seconds"] for change in node_changes)
    assert before.to_mapping()["nodes"][0]["id"] == "discover"


def test_field_freshness_must_be_a_positive_integer(tmp_path) -> None:
    from omnicrawler.core.config import ConfigParseError, load_config

    for value in (0, -1, True, "60", 1.5):
        path = tmp_path / "bad.yaml"
        path.write_text(
            "source: {kind: static_html, seeds: ['https://example.org/']}\n"
            "extract: {mode: html, fields: {price: {selector: '.p', freshness_seconds: "
            + json.dumps(value) + "}}}\n",
            encoding="utf-8",
        )
        with pytest.raises(ConfigParseError, match="freshness_seconds"):
            load_config(path)


def test_absent_field_freshness_keeps_projection_nodes_unchanged() -> None:
    before = compile_task_plan(_ir(fields={"price": {"selector": ".p"}}))
    after = compile_task_plan(_ir(fields={"price": {"selector": ".p", "freshness_seconds": 30}}))
    before_nodes = {node["id"]: node for node in before.nodes}
    after_nodes = {node["id"]: node for node in after.nodes}
    assert before_nodes["project:price"].get("freshness_seconds") is None
    assert after_nodes["project:price"].get("freshness_seconds") == 30
    assert before_nodes["fetch"] == after_nodes["fetch"]
    assert before_nodes["deliver"] == after_nodes["deliver"]
