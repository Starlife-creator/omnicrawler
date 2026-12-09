"""The explicit XML batch processor is not a parser grant. Never disable the OS worker."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline import Pipeline
from omnicrawler.plugins import signing
from omnicrawler.plugins.identity import UserIdentity
from omnicrawler.plugins.market_eligibility import catalog_compatibility
from omnicrawler.plugins.package_manifest import (
    MAINTAINER_SIGNATURE_NAME,
    MANIFEST_NAME,
    sign_creator_package,
)
from omnicrawler.plugins.plugin_broker_contracts import CAPABILITY_VERSIONS
from omnicrawler.plugins.plugin_preflight import _static_plugin_metadata
from omnicrawler.plugins.plugin_subprocess_adapter import _SubprocessSessionHost
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

NAME, VERSION, DATASET = "xml-to-records", "1.0.4", "xml-rows"
CAP = "processor.record_batch.xml"
CAPS = {"processor.record_batch": 1, CAP: 1}
BODY = b'<root><item id="001"><sku>A</sku></item><item id="002"><sku>B</sku></item><item id="001"><sku>A</sku></item></root>'
SELECTION = {"version": 1, "producer": NAME, "dataset": DATASET}


def _meta(**changes):
    metadata = dict(name=NAME, version=VERSION, execution_mode="subprocess", plugin_types=["processor", "parser"],
                    permissions=[], record_batch_v1=[DATASET], required_capabilities=CAPS)
    metadata.update(changes)
    return _static_plugin_metadata(Path("fixture/plugin.py"), "PLUGIN_METADATA = " + repr(metadata))


@pytest.mark.parametrize("roles", [["processor", "parser"], ["parser", "processor"]])
def test_xml_declares_exact_roles_and_dataset(roles):
    meta = _meta(plugin_types=roles)
    assert meta and set(meta.plugin_types) == {"processor", "parser"}
    assert meta.record_batch_v1 == (DATASET,) and not meta.permissions


@pytest.mark.parametrize("change", [
    {"name": "other"}, {"plugin_types": ["processor", "extractor"]}, {"plugin_types": ["parser"]},
    {"plugin_types": ["processor", "parser", "source"]}, {"execution_mode": "in_process"},
    {"permissions": ["records:write"]}, {"secrets": ["token"]}, {"record_batch_v1": ["other"]},
    {"record_batch_v1": [DATASET, "other"]}, {"required_capabilities": {"processor.record_batch": 1}},
    {"required_capabilities": {CAP: 1}},
])
def test_xml_scope_does_not_open_other_roles_or_permissions(change):
    with pytest.raises(ValueError, match="record_batch_v1"):
        _meta(**change)


@pytest.fixture
def market(monkeypatch):
    path = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not path:
        pytest.skip("set OMNI_TEST_MARKET_ROOT to exercise the matching XML source candidate")
    monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    return Path(path) / "candidates" / "plugins" / NAME / VERSION


def test_same_release_without_xml_capability_rejects_catalog_and_static_entry(market, monkeypatch):
    manifest = yaml.safe_load((market / "plugin.yaml").read_bytes())
    entry = (market / "plugin.py").read_text(encoding="utf-8")
    assert manifest["required_capabilities"] == CAPS and catalog_compatibility(manifest)[0] == "compatible"
    meta = _static_plugin_metadata(market / "plugin.py", entry)
    assert meta is not None and meta.required_capabilities == CAPS
    monkeypatch.delitem(CAPABILITY_VERSIONS, CAP)
    status, reason = catalog_compatibility(manifest)
    assert status == "blocked" and CAP in reason
    with pytest.raises(ValueError, match=CAP):
        _static_plugin_metadata(market / "plugin.py", entry)


def _prepare(tmp_path: Path, source: Path, *, cosign: bool = True):
    pkg = tmp_path / "plugins_installed" / NAME
    shutil.copytree(source, pkg, ignore=shutil.ignore_patterns("*.pyc", "__pycache__"))
    private, public = signing.generate_keypair()
    trust = tmp_path / "test.pub.pem"
    trust.write_bytes(public)
    if cosign:
        creator = UserIdentity("fixture", Ed25519PrivateKey.generate(), datetime.now(UTC))
        sign_creator_package(pkg, package_type="plugin", package_id=NAME, version=VERSION,
                             identity=creator, legacy_target="plugin.py")
        (pkg / MAINTAINER_SIGNATURE_NAME).write_bytes(signing.sign_bytes((pkg / MANIFEST_NAME).read_bytes(), private))
    signing.sign_file(pkg / "plugin.py", private)
    (tmp_path / "data.xml").write_bytes(BODY)
    digest_path = pkg / (MANIFEST_NAME if cosign else "plugin.py")
    task = tmp_path / "task.json"
    task.write_text(json.dumps({
        "project": {"name": "strict-xml-batch", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["data.xml"]},
        "extract": {"mode": NAME, "enrich": False, "processor_options": {"record_path": "item", "record_key": "@id"},
                    "plugin_batch": SELECTION},
        "egress": {"enabled": False}, "plugins": {
            "signature_policy": "strict", "runtime_backend": "force_subprocess", "paths": ["plugins_installed"],
            "trust_public_key": str(trust), "enabled_market_plugins": [NAME],
            "permission_grants": {NAME: {"version": VERSION, "permissions": [],
                                         "artifact_sha256": hashlib.sha256(digest_path.read_bytes()).hexdigest()}}},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }), encoding="utf-8")
    return task, pkg


def test_parser_and_default_processor_never_receive_offer(tmp_path, market, monkeypatch):
    task, entry = _prepare(tmp_path, market)
    calls = []

    def echo(host, operation, payload):
        calls.append((operation, payload))
        return {"records": [{"record_type": "xml_row", "data": {"@id": "001"}}]}

    monkeypatch.setattr(_SubprocessSessionHost, "call", echo)
    cfg = load_config(task)
    with Pipeline(cfg) as pipe:
        processor = pipe.registry.processors[NAME](cfg)
        parser = pipe.registry.parsers[NAME](cfg)
        source = (tmp_path / "data.xml").as_uri()
        result = FetchResult(CrawlRequest(source), source, 200, {}, BODY, 0)
        producer = processor.verified_batch_producer((NAME, DATASET))
        assert producer.entry_sha256 == hashlib.sha256((entry / "plugin.py").read_bytes()).hexdigest()
        with pytest.raises(ValueError, match="E_CONTRACT"):
            parser.process_batch(result, (NAME, DATASET), "test")
        with pytest.raises(ValueError, match="E_CONTRACT"):
            processor.verified_batch_producer((NAME, "other"))
        assert not calls
        for adapter in (parser, processor):
            assert adapter.process(result).records[0].data["@id"] == "001"
        assert [op for op, _ in calls] == ["parser.process", "processor.process"]
        assert all("record_batch_offer" not in body for _, body in calls)


def test_maintainer_entry_only_cannot_grant_xml_batch(tmp_path, market, monkeypatch):
    task, _ = _prepare(tmp_path, market, cosign=False)
    monkeypatch.setattr(_SubprocessSessionHost, "call", lambda *a: pytest.fail("unattested XML worker was called"))
    cfg = load_config(task)
    with Pipeline(cfg) as pipe:
        with pytest.raises(ValueError, match="E_CONTRACT"):
            pipe.registry.processors[NAME](cfg).verified_batch_producer((NAME, DATASET))


@pytest.mark.skipif(sys.platform != "linux", reason="requires the strict Linux worker, not a Windows mock")
def test_xml_candidate_strict_local_delivery_and_failure_preserves_files(tmp_path, market):
    task, pkg = _prepare(tmp_path, market)
    app = ApplicationService(task)
    ok = app.run()
    assert (ok["status"], ok["records"], ok["errors"]) == ("succeeded", 2, 0)
    files = {ext: Path(ok["export"]["files"][ext]) for ext in ("csv", "jsonl")}
    saved = {ext: f.read_bytes() for ext, f in files.items()}
    rows = [json.loads(line) for line in saved["jsonl"].splitlines()]
    assert {r["data"]["@id"] for r in rows} == {"001", "002"}
    assert {r["record_type"] for r in rows} == {"plugin.xml-to-records.xml-rows"}
    for row in rows:
        evidence = row["evidence"]["plugin_batch"]
        assert (evidence["run_id"], evidence["version"]) == (ok["run_id"], VERSION)
        assert evidence["entry_sha256"] == hashlib.sha256((pkg / "plugin.py").read_bytes()).hexdigest()
        assert evidence["input_sha256"] == hashlib.sha256(BODY).hexdigest()
    with files["csv"].open(encoding="utf-8-sig", newline="") as f:
        data = list(csv.DictReader(f))
    assert len(data) == 2
    id_col = next(k for k in data[0] if k.lstrip("'").split(".")[-1] == "@id")
    assert {r[id_col] for r in data} == {"001", "002"}
    with StateStore(load_config(task).workspace / "state.sqlite3") as state:
        stored = state.rows("SELECT data_json FROM records WHERE run_id=?", (ok["run_id"],))
        assert {json.loads(r["data_json"])["@id"] for r in stored} == {"001", "002"}
    (tmp_path / "data.xml").write_bytes(BODY.replace(b"<sku>A</sku>", b"<sku>changed</sku>", 1))
    with pytest.raises(ValueError, match="已保留旧导出"):
        app.run()
    assert {ext: f.read_bytes() for ext, f in files.items()} == saved
