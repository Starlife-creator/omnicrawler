"""Compile effective consumer roles, never a grant or a provider selection."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.commands.plan import execute
from omnicrawler.core.config import load_config
from omnicrawler.pipeline.registry import build_registry
from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan, diff_plans
from omnicrawler.pipeline_ops.task_ir import TaskIR, template_fragment
from omnicrawler.plugins.plugin_selection import task_references
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.templates.recipe_engine import compose_recipe

_NAME = "notice-method"
_OPTIONAL = {"plugin_exporters": [_NAME], "optional_plugin_exporters": [_NAME.upper()]}
_BASE = {
    "project": {"name": "fixture", "root": ".", "workspace": "work"},
    "source": {"kind": "file", "local_files": ["local.json"]},
    "extract": {"mode": "json", "item_path": "$[*]"},
    "plugins": {"enabled_market_plugins": [_NAME]},
}


def _task(root: Path, extra: dict[str, Any]) -> Path:
    (root / "local.json").write_text('[{"ref":"notice-1"}]', encoding="utf-8")
    path = root / "task.yaml"
    path.write_text(json.dumps({**_BASE, **extra}), encoding="utf-8")
    return path


@pytest.mark.parametrize(("slot", "extra"), [
    ("source.kind", {"source": {"kind": _NAME, "local_files": ["local.json"]}}),
    ("extract.mode", {"extract": {"mode": _NAME}}),
    ("extract.parser", {"extract": {"parser": _NAME}}),
    ("extract.extractor", {"extract": {"extractor": _NAME}}),
    ("transformers", {"transformers": [_NAME]}),
    ("transformers", {"transformers": [{"name": _NAME, "options": {"fixture": "hidden-value"}}]}),
    ("outputs.exporter", {"outputs": {"exporter": _NAME}}),
    ("outputs.plugin_exporters", {"outputs": {"plugin_exporters": [_NAME]}}),
    ("transformers", {"outputs": _OPTIONAL, "transformers": [_NAME]}),
    ("extract.parser", {"extract": {"parser": _NAME, "mode": "unused-mode"}}),
])
def test_compiled_direct_consumer_needs_capability_not_permission(
    tmp_path: Path, slot: str, extra: dict[str, Any],
) -> None:
    path = _task(tmp_path, extra)
    cfg = load_config(path)
    assert slot in task_references(cfg)[_NAME]
    result = execute(str(path))
    assert result["capabilities"] == result["permissions"]["components"] == ["plugin"]
    assert result["ir"]["capabilities"] == TaskIR.from_config(cfg.raw).capabilities
    assert result["config"]["plugins"]["permission_grants"] == {}
    message = result["explanation"][-1]
    assert slot in message and "未核验" in message
    assert _NAME not in message and "hidden-value" not in message
    if slot != "outputs.plugin_exporters":
        assert "outputs.plugin_exporters" not in message
    if slot == "extract.parser":
        assert "extract.mode" not in message
    service = ApplicationService(path)
    blocked = service.compile(available_capabilities=[])
    assert blocked["conflicts"] == ["缺少运行能力: plugin"]
    present = service.compile(available_capabilities=["plugin"])
    assert present["conflicts"] == []
    assert present["explanation"] == result["explanation"]
    assert present["plan_hash"] == blocked["plan_hash"] == result["plan_hash"]


@pytest.mark.parametrize("extra", [
    {}, {"plugins": {}}, {"plugins": {"enabled_market_plugins": ["json"]}},
    {"extract": {"mode": "unknown", "extractor": "component-article"}},
    {"outputs": _OPTIONAL},
    {"outputs": {"plugin_exporters": [_NAME]}, "plugins": {"fail_open": True}},
    {"outputs": {"exporter": "default", "plugin_exporters": ["default"]}},
    {"plugins": {"permission_grants": {_NAME: {"task_scope": "on_demand", "artifact_sha256": "0" * 64}}}},
])
def test_unused_and_optional_declarations_do_not_require_plugins(tmp_path: Path, extra: dict[str, Any]) -> None:
    plan = ApplicationService(_task(tmp_path, extra)).compile(available_capabilities=[])
    assert plan["capabilities"] == plan["conflicts"] == []
    assert all("插件" not in line for line in plan["explanation"])


def test_auth_is_not_a_data_method_or_a_new_permission(tmp_path: Path) -> None:
    path = _task(tmp_path, {"auth": {"provider": "form"}})
    plan = ApplicationService(path).compile(available_capabilities=[])
    assert task_references(load_config(path))["form"] == {"auth.provider"}
    assert plan["permissions"]["credentials"]["required"] is True
    assert plan["capabilities"] == plan["conflicts"] == []
    assert plan["config"]["plugins"]["permission_grants"] == {}


def test_unknown_or_disabled_method_still_needs_a_provider(tmp_path: Path) -> None:
    plan = ApplicationService(_task(tmp_path, {
        "extract": {"parser": "unverified-name"}, "plugins": {"enabled_market_plugins": []},
    })).compile(available_capabilities=[])
    assert plan["conflicts"] == ["缺少运行能力: plugin"]
    assert "extract.parser" in plan["explanation"][-1]
    assert plan["config"]["plugins"]["enabled_market_plugins"] == []


def test_plan_follows_effective_recipe_and_merge_not_discarded_passthrough() -> None:
    base = TaskIR.from_config(_BASE)
    recipe = {"extract": {"parser": _NAME}, "transformers": ["local-alias"]}
    full = TaskIR.from_config(compose_recipe(_BASE, recipe))
    fragment = base.merge_fragment(template_fragment(recipe))
    assert "transformers" not in fragment.to_config()
    full_plan = compile_task_plan(full.merge_fragment({"capabilities": []}))
    partial = compile_task_plan(TaskIR.from_mapping(fragment.to_mapping()))
    plain = compile_task_plan(base)
    assert partial.capabilities == full_plan.capabilities == ("plugin",)
    assert "transformers" in full_plan.explanation[-1] and "transformers" not in partial.explanation[-1]
    assert "extract.parser" in partial.explanation[-1]
    assert plain.estimates == full_plan.estimates == partial.estimates
    assert plain.plan_hash != full_plan.plan_hash != partial.plan_hash
    assert "capabilities[0]" in {row["path"] for row in diff_plans(plain, partial)}
    removed = fragment.merge_fragment({"quality": {"extract": {"parser": ""}}})
    assert compile_task_plan(removed).capabilities == ()
    assert compile_task_plan(base.merge_fragment(template_fragment({"transformers": [_NAME]}))).capabilities == ()


def test_roundtrip_does_not_turn_inferred_requirements_into_manual_declarations() -> None:
    ir = TaskIR.from_config({**_BASE, "extract": {"parser": _NAME}})
    first = compile_task_plan(ir)
    assert first.capabilities == ("plugin",)
    edited = TaskIR.from_mapping(first.ir).merge_fragment({"quality": {"extract": {"parser": ""}}})
    assert compile_task_plan(edited).capabilities == ()
    explicit = ir.merge_fragment({"capabilities": ["plugin"]})
    retained = TaskIR.from_mapping(compile_task_plan(explicit).ir)
    assert compile_task_plan(retained.merge_fragment({"quality": {"extract": {"parser": ""}}})).capabilities == ("plugin",)


def test_compiler_does_not_read_catalog_or_change_existing_declarations(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_lookup(*args: Any, **kwargs: Any) -> None:
        pytest.fail("compile must not load templates or plugins")

    monkeypatch.setattr("omnicrawler.templates.template_catalog.bundled_template_catalog", no_lookup)
    monkeypatch.setattr("omnicrawler.pipeline.registry.load_local_plugins", no_lookup)
    ir = TaskIR.from_config({
        **_BASE, "source": {**_BASE["source"], "seed_template_overrides": {"fixture": "unresolved"}},
        "extract": {"parser": _NAME}, "transformers": [_NAME, _NAME],
    }).merge_fragment({"capabilities": ["browser"]})
    snapshot = ir.to_mapping()
    plan = compile_task_plan(ir, available_capabilities=[])
    assert plan.capabilities == ("browser", "plugin")
    assert plan.conflicts == ("缺少运行能力: browser, plugin",)
    assert plan.explanation[-1].count("transformers") == 1
    assert ir.to_mapping() == snapshot
    assert compile_task_plan(ir).plan_hash == plan.plan_hash


def test_builtin_slots_match_host_registry_without_loading_plugins() -> None:
    registry = build_registry()
    try:
        for kind in registry.sources:
            assert "plugin" not in compile_task_plan(TaskIR.from_config({"source": {"kind": kind}})).capabilities
        for name in (*registry.processors, "auto"):
            assert compile_task_plan(TaskIR.from_config({"extract": {"mode": name}})).capabilities == ()
        for name in registry.extractors:
            assert compile_task_plan(TaskIR.from_config({"extract": {"extractor": name}})).capabilities == ()
        for name in registry.exporters:
            assert compile_task_plan(TaskIR.from_config({"outputs": {"exporter": name}})).capabilities == ()
        assert not registry.parsers and not registry.transformers and not registry.auth_providers
    finally:
        registry.close()
