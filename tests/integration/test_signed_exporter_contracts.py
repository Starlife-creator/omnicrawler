"""Official market plugin acceptance through the stock, strict runtime."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path

import pytest

from omnicrawler.plugins.market_client import download_and_verify, verify_installed
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.plugin_application import PluginApplicationService


def _signed_plugins(tmp_path, monkeypatch, plugin_ids):
    configured = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not configured:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to exercise official market packages")
    market = Path(configured).resolve()
    trust = str(Path(__file__).resolve().parents[2] / "configs/plugin_trust.pub.pem")
    installed = tmp_path / "plugins_installed"
    for plugin_id in plugin_ids:
        download_and_verify(plugin_id, str(market), installed, trust)
        valid, reason = verify_installed(installed, plugin_id, trust)
        assert valid, reason
    monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    service = PluginApplicationService(installed, trust)
    plugin_settings = {"signature_policy": "strict", "trust_public_key": trust}
    for plugin_id in plugin_ids:
        expected = set() if plugin_id == "url-canonicalizer" else {"records:read", "artifacts:write"}
        grant = service.authorize_activation(service.preview_activation(plugin_id))
        assert set(grant.permissions) == expected
        plugin_settings = service.enable_project_plugin(plugin_settings, grant)
    return plugin_settings


def _run_fixture(tmp_path, settings, rows, *, outputs=None, transformers=None):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    task = tmp_path / "task.json"
    config = {
        "project": {"name": "signed-exporter-contract", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "enrich": False, "fields": {
            key: {"path": key, "type": "text"} for key in ("id", "title", "document_url")
        }},
        "egress": {"enabled": False},
        "plugins": settings,
        "transformers": transformers or [],
        "outputs": {"xlsx": False, **(outputs or {})},
    }
    task.write_text(json.dumps(config), encoding="utf-8")
    report = ApplicationService(task).run()
    assert (report["status"], report["errors"], report["records"]) == ("succeeded", 0, len(rows))
    return report


def test_current_signed_exporters_read_every_run_page_and_deliver(tmp_path, monkeypatch):
    """Production operation exporter.export must work for both official packages."""
    settings = _signed_plugins(tmp_path, monkeypatch, ("csv-io", "export-jsonl"))
    rows = [{"id": f"{n:04d}", "title": f"Part {n}, sample"} for n in range(105)]
    report = _run_fixture(tmp_path, settings, rows, outputs={
        "plugin_exporters": ["csv-io", "export-jsonl"],
        "exporter_options": {
            "csv-io": {"name": "signed-contract.csv", "fields": ["id", "title"]},
            "export-jsonl": {"name": "signed-contract.jsonl"},
        },
    })
    output = tmp_path / "work/output"
    exports = report["export"]["plugin_exporters"]
    for plugin_id, suffix in (("csv-io", "csv"), ("export-jsonl", "jsonl")):
        receipt = exports[plugin_id]
        assert receipt["count"] == 105
        artifact, = output.rglob(f"signed-contract.{suffix}")
        assert hashlib.sha256(artifact.read_bytes()).hexdigest() == receipt["artifact"]["sha256"]
        if suffix == "csv":
            with artifact.open(encoding="utf-8-sig", newline="") as stream:
                given = list(csv.DictReader(stream))
        else:
            given = [json.loads(line) for line in artifact.read_text(encoding="utf-8").splitlines()]
        assert sorted(given, key=lambda row: row["id"]) == rows


def test_current_signed_url_transformer_does_not_add_an_empty_key_for_missing_input(tmp_path, monkeypatch):
    settings = _signed_plugins(tmp_path, monkeypatch, ("url-canonicalizer",))
    transformers = [{"name": "url-canonicalizer", "options": {"field": "document_url"}}]
    source_url = "HTTPS://example.invalid/list?b=2&utm_source=samples&a=1#section"
    rows = [
        {"id": "0001", "title": "Linked", "document_url": source_url},
        {"id": "0002", "title": "Missing"},
    ]
    report = _run_fixture(tmp_path, settings, rows, transformers=transformers)
    output = Path(report["export"]["files"]["jsonl"])
    data = {row["data"]["id"]: row["data"] for row in map(json.loads, output.read_text(encoding="utf-8").splitlines())}
    assert data["0001"]["_url_key"] == "https://example.invalid/list?a=1&b=2"
    assert "_url_key" not in data["0002"] and "document_url" not in data["0002"]
