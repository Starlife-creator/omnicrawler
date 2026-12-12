"""Selection, registration, execution and delivery are distinct outcomes."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline
from omnicrawler.plugins.plugin_dependency_check import active_plugin_dependency_issues
from omnicrawler.plugins.plugin_loader import load_local_plugins
from omnicrawler.plugins.plugin_registry import Registry
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


def _task(tmp_path, *, plugins=None, outputs=None, mode="json"):
    source = tmp_path / "notice.json"
    source.write_bytes(b'[{"id":"0007","title":"fixture"}]')
    task = tmp_path / "task.json"
    task.write_text(json.dumps({
        "project": {"name": "task-selection", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": mode, "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "egress": {"enabled": False}, "plugins": plugins or {},
        "outputs": {"xlsx": False, **(outputs or {})},
    }), encoding="utf-8")
    return task


def _activate(tmp_path, *names):
    market = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not market:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to exercise signed market packages")
    from omnicrawler.plugins import market_client
    from omnicrawler.services.plugin_application import PluginApplicationService

    installed = tmp_path / "plugins_installed"
    trust = str(Path(__file__).resolve().parents[2] / "configs/plugin_trust.pub.pem")
    service = PluginApplicationService(installed, trust)
    plugins = {"paths": [installed.name], "trust_public_key": trust, "signature_policy": "strict"}
    for name in names:
        market_client.download_and_verify(name, market, installed, trust)
        preview = service.authorize_activation(service.preview_activation(name))
        plugins = service.enable_project_plugin(plugins, preview)
    return plugins


def test_unregistered_optional_is_a_failed_attempt_not_a_lost_delivery(tmp_path):
    outputs = {"plugin_exporters": ["missing"], "optional_plugin_exporters": ["missing"]}
    service = ApplicationService(_task(tmp_path, outputs=outputs))
    result = service.run()
    assert result["status"] == "partial_success"
    attempt = result["export"]["delivery_outcome"]["exporters"]["missing"]
    assert attempt == {"required": False, "status": "failed", "reason": "exporter_unavailable"}
    output = tmp_path / "work/output/records.jsonl"
    assert json.loads(output.read_bytes())["data"] == {"id": "0007"}
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        key = f"{result['run_id']}:export:missing"
        assert state.export_receipt_status(key) == "failed"
    with pytest.raises(KeyError, match="missing"):
        service.export(result["run_id"], retry_exporter="missing")
    with pytest.raises(KeyError, match="missing"):
        ApplicationService(_task(tmp_path, outputs={"plugin_exporters": ["missing"]})).run()


def test_partial_registration_is_invisible_and_releases_resource(tmp_path):
    entry = tmp_path / "local.py"
    entry.write_text("""
PLUGIN_METADATA = {"name": "local", "execution_mode": "in_process"}
class Tracked:
    def close(self):
        self.closed.append("closed")
def register(registry):
    resource = Tracked()
    resource.closed = registry.sources["probe"]()
    registry.track_resource(resource)
    registry.register_source("partial", lambda: None)
    registry.register_hook("before_export", lambda: "uncommitted")
    raise ValueError("interrupted")
""", encoding="utf-8")
    closed = []
    registry = Registry()
    registry.register_source("probe", lambda: closed)
    registry.register_hook("before_export", lambda: "committed")
    load_local_plugins(registry, [str(entry)], tmp_path, fail_open=True, signature_policy="developer")
    assert "interrupted" in registry.plugin_errors[-1]["error"]
    assert closed == ["closed"]
    assert set(registry.sources) == {"probe"} and registry.emit("before_export") == ["committed"]
    assert not registry.plugins


def test_signed_unrelated_never_resolves_dependencies_but_guards_remain(tmp_path, monkeypatch):
    from omnicrawler.plugins import plugin_dep_roots

    paper = "academic-paper-downloader"
    plugins = _activate(tmp_path, paper, "validate-items", "field-alias")
    original = plugin_dep_roots.resolve_dependency_roots

    def refuse_paper(dependencies):
        if any(item.get("name") == "pypdf" for item in dependencies):
            return plugin_dep_roots.DependencyRoots(incompatible=("pypdf fixture",))
        return original(dependencies)

    monkeypatch.setattr(plugin_dep_roots, "resolve_dependency_roots", refuse_paper)
    config = load_config(_task(tmp_path, plugins=plugins))
    assert not list(active_plugin_dependency_issues(config))
    with Pipeline(config) as pipeline:
        assert list(pipeline.registry.hooks) == ["before_export"]
        assert paper not in pipeline.registry.sources
        assert "field-alias" not in pipeline.registry.transformers
    with pytest.raises(RuntimeError, match="pypdf fixture"):
        Pipeline(load_config(_task(tmp_path, plugins=plugins, mode=paper)))


def test_signed_optional_permission_failure_does_not_run_or_publish_the_extra(tmp_path):
    name = "feed-builder"
    plugins = _activate(tmp_path, name)
    plugins["permission_grants"][name]["permissions"] = []
    outputs = {"plugin_exporters": [name], "optional_plugin_exporters": [name]}
    result = ApplicationService(_task(tmp_path, plugins=plugins, outputs=outputs)).run()
    assert result["status"] == "partial_success"
    assert result["export"]["delivery_outcome"]["exporters"][name]["reason"] == "E_PERMISSION"
    assert result["export"]["plugin_exporters"] == {}
    assert json.loads((tmp_path / "work/output/records.jsonl").read_bytes())["data"]["id"] == "0007"
    outputs["optional_plugin_exporters"] = []
    with pytest.raises(PermissionError, match="not approved"):
        ApplicationService(_task(tmp_path, plugins=plugins, outputs=outputs)).run()


def test_missing_automatic_guard_stops_task_before_any_publication(tmp_path):
    plugins = _activate(tmp_path, "validate-items")
    entry = tmp_path / "plugins_installed/validate-items/plugin.py"
    entry.rename(entry.with_suffix(".unavailable"))
    with pytest.raises(RuntimeError, match="validate-items"):
        ApplicationService(_task(tmp_path, plugins=plugins)).run()
    assert not (tmp_path / "work/output/records.jsonl").exists()


def test_signed_unrelated_paper_does_not_break_offline_regression_or_replace_selected_mode(tmp_path):
    from omnicrawler.services.regression_library import verify_regression_fixtures

    paper = "academic-paper-downloader"
    plugins = _activate(tmp_path, paper)
    task = _task(tmp_path, plugins=plugins)
    assert ApplicationService(task).run()["status"] == "succeeded"
    report = verify_regression_fixtures(load_config(task))
    assert report["ok"] and report["results"][0]["processor"] == "json"
    # The network-capable processor itself must still be refused in an offline replay.
    with pytest.raises(RuntimeError, match="Egress Broker"):
        verify_regression_fixtures(load_config(_task(tmp_path, plugins=plugins, mode=paper)))
    disabled = {**plugins, "enabled_market_plugins": []}
    report = verify_regression_fixtures(load_config(_task(tmp_path, plugins=disabled, mode=paper)))
    assert not report["ok"] and report["results"][0]["processor"] == paper


def test_later_missing_guard_releases_signed_paper_capability(tmp_path, monkeypatch):
    from omnicrawler.pipeline import build_registry
    from omnicrawler.security.egress import EgressBroker

    paper = "academic-paper-downloader"
    plugins = _activate(tmp_path, paper, "validate-items")
    # Only the earlier unit is discovered. The required guard remains enabled.
    plugins["paths"] = [f"plugins_installed/{paper}"]
    config = load_config(_task(tmp_path, plugins=plugins, mode=paper))
    broker = EgressBroker(config)
    issue = broker.issue_capability
    issued = []

    def observe(*args, **kwargs):
        capability = issue(*args, **kwargs)
        issued.append(capability)
        return capability

    monkeypatch.setattr(broker, "issue_capability", observe)
    try:
        with pytest.raises(RuntimeError, match="validate-items"):
            build_registry(config, egress=broker, for_task=True)
        issued_count = len(issued)
        active_count = len(broker._capability_counts)
        assert (issued_count, active_count) == (1, 0)
    finally:
        for capability in issued:
            broker.revoke_capability(capability)
