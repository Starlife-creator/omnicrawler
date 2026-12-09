"""Strict-process tests for unsigned market candidates using ephemeral test keys only."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from omnicrawler.plugins import signing
from omnicrawler.services.application_service import ApplicationService


@pytest.fixture
def market_fixture(monkeypatch):
    market = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not market:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to exercise unsigned source candidates")
    root = Path(market)
    monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    return root, json.loads((root / "validation/plugins/fixtures/p10-delivery.json").read_text(encoding="utf-8"))


def _application(tmp_path, market, plugin_id, version, suffix, body, options=None, *, batch=False):
    package_source = market / "candidates/plugins" / plugin_id / version / "plugin.py"
    plugin = tmp_path / "plugins_installed" / plugin_id / "plugin.py"
    plugin.parent.mkdir(parents=True)
    plugin.write_bytes(package_source.read_bytes())
    private, public = signing.generate_keypair()
    trust = tmp_path / "temporary-test.pub.pem"
    trust.write_bytes(public)
    signing.sign_file(plugin, private)
    file = tmp_path / f"data.{suffix}"
    file.write_bytes(body.encode("utf-8"))
    task = tmp_path / "task.json"
    extract = {"mode": plugin_id, "enrich": False, "processor_options": options or {}}
    if batch:
        extract["plugin_batch"] = {"version": 1, "producer": plugin_id, "dataset": "csv-rows"}
    task.write_text(json.dumps({
        "project": {"name": "candidate-data-contract", "workspace": "work"},
        "source": {"kind": "file", "local_files": [file.name]},
        "extract": extract,
        "egress": {"enabled": False},
        "plugins": {
            "signature_policy": "strict", "paths": ["plugins_installed"],
            "enabled_market_plugins": [plugin_id], "trust_public_key": str(trust),
            "permission_grants": {plugin_id: {
                "version": version, "permissions": [],
                "artifact_sha256": hashlib.sha256(plugin.read_bytes()).hexdigest(),
            }},
        },
        "outputs": {"xlsx": False},
    }), encoding="utf-8")
    return ApplicationService(task), file


def _rows(report):
    content = Path(report["export"]["files"]["jsonl"]).read_text(encoding="utf-8")
    return [json.loads(line)["data"] for line in content.splitlines()]


def test_candidate_csv_corrupt_quote_never_publishes_partial_rows(tmp_path, market_fixture):
    market, fixture = market_fixture
    app, path = _application(tmp_path, market, "csv-to-records", "1.0.4", "csv", fixture["csv_valid"])
    first = app.run()
    assert first["status"] == "succeeded"
    data = _rows(first)
    assert {(r["id"], r["notes"]) for r in data} == {("001", "alpha\r\nbeta"), ("002", 'quoth "OK"')}
    path.write_bytes(fixture["csv_truncated"].encode("utf-8"))
    # A distinct workspace avoids confusing a previous frontier with this bad source.
    test_task = tmp_path / "task.json"
    config = json.loads(test_task.read_text(encoding="utf-8"))
    config["project"]["workspace"] = "bad-run-workspace"
    test_task.write_text(json.dumps(config), encoding="utf-8")
    bad = ApplicationService(test_task).run()
    assert bad["status"] != "succeeded" and bad["errors"] > 0 and bad["records"] == 0


def test_candidate_merge_and_xml_keep_semantics_in_main_delivery(tmp_path, market_fixture):
    market, fixture = market_fixture
    merges, xmls = tmp_path / "merge", tmp_path / "xml"
    merges.mkdir()
    xmls.mkdir()
    merge, _ = _application(merges, market, "record-merge", "1.1.1", "json", json.dumps({"batches": fixture["batches"]}),
                            {"key": ["left", "right"], "trust": ["preferred", "secondary"]})
    merged = merge.run()
    assert merged["status"] == "succeeded" and merged["records"] == 3
    target = next(item for item in _rows(merged) if item.get("left") == "A|B")
    assert target["flag"] is True
    flag = next(item for item in target["_conflicts"] if item["field"] == "flag")
    assert type(flag["discarded"]) is int and flag["discarded"] == 1

    xml, _ = _application(xmls, market, "xml-to-records", "1.0.3", "xml", fixture["xml"], {"record_path": "r"})
    converted = xml.run()
    assert converted["status"] == "succeeded" and converted["records"] == 3
    target = next(item for item in _rows(converted) if item.get("@{urn:a}id") == "A")
    assert target["@{urn:b}id"] == "B" and target["#text"] == "x z!"
    assert target["b"]["#text"] == "y tail"



def test_candidate_csv_batch_offer_and_required_delivery_use_real_worker(tmp_path, market_fixture):
    market, _ = market_fixture
    app, path = _application(
        tmp_path, market, "csv-to-records", "1.0.4", "csv",
        "sku,title\n001,alpha\n002,beta\n001,alpha\n", {"batch_key": "sku"}, batch=True,
    )
    first = app.run()
    assert (first["status"], first["records"]) == ("succeeded", 2)
    delivered = Path(first["export"]["files"]["jsonl"])
    good = delivered.read_bytes()
    rows = [json.loads(line) for line in good.splitlines()]
    assert {row["data"]["sku"] for row in rows} == {"001", "002"}
    assert all(row["record_type"] == "plugin.csv-to-records.csv-rows" for row in rows)
    assert all(row["evidence"]["plugin_batch"]["producer"] == "csv-to-records" for row in rows)
    path.write_text("sku,title\n001,alpha\n001,different\n", encoding="utf-8")
    with pytest.raises(ValueError, match="已保留旧导出"):
        app.run()
    assert delivered.read_bytes() == good
