"""Opt-in checks against today's verified catalog, never an unsigned candidate or a mocked worker."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import ExtractedRecord
from omnicrawler.pipeline.registry import build_registry
from omnicrawler.plugins import market_client
from omnicrawler.plugins.market_eligibility import catalog_compatibility
from omnicrawler.plugins.plugin_subprocess_adapter import SubprocessTransformerAdapter
from omnicrawler.security.egress import EgressBroker
from omnicrawler.services.plugin_application import PluginApplicationService


@pytest.fixture(scope="module")
def signed_market():
    source = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not source:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to the signed local market checkout")
    trust = Path(__file__).resolve().parents[2] / "configs/plugin_trust.pub.pem"
    location = str(Path(source).resolve())
    catalog = market_client.fetch_catalog_verified(location, str(trust))
    return location, str(trust), {entry["id"]: entry for entry in catalog["plugins"]}


def _install(signed_market, plugin_id, dest):
    location, trust, entries = signed_market
    entry = entries[plugin_id]
    market_client.download_and_verify(
        plugin_id, location, dest, trust, expected_entry_sha256=market_client.catalog_entry_identity(entry),
    )
    service = PluginApplicationService(dest, trust)
    activation = service.authorize_activation(service.preview_activation(plugin_id))
    assert activation.version == entry["version"]
    assert activation.artifact_sha256 == entry["package_manifest_sha256"]
    return service.enable_project_plugin(
        {"paths": [dest.name], "trust_public_key": trust, "signature_policy": "strict"}, activation,
    )


def _config(root, settings):
    config_path = root / "task.json"
    config_path.write_text(json.dumps({
        "project": {"name": "contracts", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "plugins": settings, "egress": {"enabled": False},
    }), encoding="utf-8")
    (root / "input.json").write_text("[]", encoding="utf-8")
    return load_config(config_path)


@pytest.mark.parametrize("plugin_id", [
    "academic-paper-downloader", "json-schema-lite", "retry-budget", "tideprint-gate", "validate-items", "field-alias",
])
def test_current_official_entries_register_only_declared_callbacks(tmp_path, signed_market, plugin_id):
    """An old on_error broadcast is not evidence of a subscription in the signed revision."""
    entry = signed_market[2][plugin_id]
    dest = tmp_path / "plugins_installed"
    status, reason = catalog_compatibility(entry)
    if status == "incompatible":
        with pytest.raises(ValueError) as refused:
            _install(signed_market, plugin_id, dest)
        assert reason in str(refused.value)
        assert not (dest / plugin_id).exists()
        return
    assert status == "compatible", reason
    config = _config(tmp_path, _install(signed_market, plugin_id, dest))
    registry = build_registry(config, egress=EgressBroker(config))
    try:
        [meta] = [p for p in registry.plugins if p.name == plugin_id]
        assert set(meta.plugin_types) == set(entry["plugin_types"])
        if "hook" in meta.plugin_types:
            assert meta.hook_events, "Audited market hooks must explicitly declare their subscriptions"
        assert set(registry.hooks) == set(meta.hook_events or ())
        assert all(len(callbacks) == 1 for callbacks in registry.hooks.values())
        assert not registry.plugin_errors
        if plugin_id == "field-alias":
            assert plugin_id in registry.transformers and plugin_id not in registry.processors
    finally:
        registry.close()


def test_official_field_alias_strict_worker_keeps_canonical_value_and_conflict_evidence(tmp_path, signed_market):
    """This test requires a supported OS-confined worker; never substitute in-process calls."""
    plugin_id = "field-alias"
    cfg = _config(tmp_path, _install(signed_market, plugin_id, tmp_path / "plugins_installed"))
    registry = build_registry(cfg, egress=EgressBroker(cfg))
    try:
        transform = registry.transformers[plugin_id](cfg, {"aliases": {"name": ["label"]}, "drop_source": True})
        assert isinstance(transform, SubprocessTransformerAdapter)
        record = ExtractedRecord("https://fixture.invalid/id", "fixture", {"name": "kept", "label": "other"},
                                 {"_field_alias_conflicts": {"note": "preexisting evidence"}})
        actual = transform.transform(record)
        assert isinstance(actual, ExtractedRecord)
        assert actual.data == {"name": "kept"}
        assert actual.evidence == {
            "_field_alias_conflicts": {"note": "preexisting evidence"},
            "_field_alias_conflicts_2": [{"field": "name", "values": {"name": "kept", "label": "other"}}],
        }
        assert (actual.source_url, actual.record_type) == (record.source_url, record.record_type)
        fresh = transform.transform(ExtractedRecord(record.source_url, "fixture", {"label": "filled"}, {}))
        assert fresh == {"name": "filled"}
    finally:
        registry.close()
