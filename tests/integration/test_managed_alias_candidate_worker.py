"""Opt-in offline application gate: exact test-signed alias and *managed* redaction candidates."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from omnicrawler.quality.delivery_privacy import DeliveryPrivacy


def test_managed_field_policy_covers_all_alias_collision_values_and_copied_evidence():
    from collections import Counter

    policy = DeliveryPrivacy(enabled=True, rules={("customer_code",): "remove"})
    data = {"customer_code": "synthetic-owner-one", "alternate": "synthetic-owner-two", "public": "free"}
    evidence = {"alternate": {"raw_value": "synthetic-owner-two"},
                "unstructured": "candidate synthetic-owner-two not selected",
                "_field_alias_conflicts_2": [{"field": "customer_code",
                 "values": {"customer_code": "synthetic-owner-one", "alternate": "synthetic-owner-two"}}],
                "_field_alias_conflicts": {"unrelated": "leave evidence"}, "public": "free"}
    clean, audit = policy.record(data, evidence, Counter())
    assert clean == {"public": "free"} and audit["public"] == "free"
    assert "synthetic-owner" not in json.dumps(audit)
    assert audit["_field_alias_conflicts"] == {"unrelated": "leave evidence"}
    assert evidence["alternate"]["raw_value"] == data["alternate"]  # inputs untouched



def test_previous_export_receipt_is_invalidated_by_stronger_evidence_protection():
    policy = DeliveryPrivacy(enabled=True, rules={("customer_code",): "remove"})
    previous = json.dumps([1, True, sorted(policy.kinds), policy.action,
                           [[["customer_code"], "remove"]], []], ensure_ascii=False, separators=(",", ":")).encode()
    assert policy.fingerprint() != hashlib.sha256(previous).hexdigest()


def test_managed_alias_candidates_deliver_no_conflict_raw_or_evidence(tmp_path, caplog):
    market = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not market:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT on a worker-capable Linux host")
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from omnicrawler.plugins import signing
    from omnicrawler.plugins.identity import UserIdentity
    from omnicrawler.plugins.package_manifest import (
        MAINTAINER_SIGNATURE_NAME,
        MANIFEST_NAME,
        sign_creator_package,
    )
    from omnicrawler.services.application_service import ApplicationService
    from omnicrawler.services.plugin_application import PluginApplicationService

    ident = UserIdentity("test-fixture", Ed25519PrivateKey.generate(), datetime.now(UTC))
    private, public = signing.generate_keypair()
    trust = tmp_path / "test-trust.pub.pem"
    trust.write_bytes(public)
    plugins = tmp_path / "plugins"
    settings = {"paths": [str(plugins)], "trust_public_key": str(trust), "signature_policy": "strict"}
    service = PluginApplicationService(plugins, str(trust))
    for name, version in (("field-alias", "1.1.1"), ("mask-sensitive", "1.2.1")):
        source = Path(market) / "candidates" / "plugins" / name / version
        dest = plugins / name
        shutil.copytree(source, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        signed = sign_creator_package(dest, package_type="plugin", package_id=name, version=version,
                                      identity=ident, legacy_target="plugin.py")
        (dest / MAINTAINER_SIGNATURE_NAME).write_bytes(signing.sign_bytes((dest / MANIFEST_NAME).read_bytes(), private))
        signing.sign_file(dest / "plugin.py", private)
        preview = service.authorize_activation(service.preview_activation(name))
        assert preview.artifact_sha256 == signed.manifest_sha256
        settings = service.enable_project_plugin(settings, preview)
    rows = [{"id": "first", "customer_code": "synthetic-owner-one", "alternate": "synthetic-owner-two",
             "email": "fixture.writer@example.invalid"}, {"id": "second", "alternate": "synthetic-owner-three"}]
    (tmp_path / "source.json").write_text(json.dumps(rows))
    config = {"project": {"name": "alias-and-managed-mask", "workspace": "work"}, "plugins": settings,
              "source": {"kind": "file", "local_files": ["source.json"]},
              "extract": {"mode": "json", "item_path": "$[*]",
                          "fields": {f: {"path": f} for f in ("id", "customer_code", "alternate", "email")}},
              "transformers": [{"name": "field-alias",
                                "options": {"aliases": {"customer_code": ["alternate"]}, "drop_source": True}},
                               {"name": "mask-sensitive", "options": {"engine": "host"}}],
              "outputs": {"jsonl": True, "csv": True, "xlsx": False,
                          "privacy": {"enabled": True, "action": "label",
                                      "rules": [{"path": ["customer_code"], "action": "remove"}]}},
              "egress": {"enabled": False}}
    task = tmp_path / "task.json"
    task.write_text(json.dumps(config))
    result = ApplicationService(task).run()
    assert (result["status"], result["records"], result["errors"]) == ("succeeded", 2, 0)
    out = tmp_path / "work" / "output"
    jsonl = (out / "records.jsonl").read_text()
    csv_text = (out / "records.csv").read_text(encoding="utf-8-sig")
    with closing(sqlite3.connect(tmp_path / "work" / "state.sqlite3")) as db:
        rows_db = db.execute("SELECT data_json, evidence_json FROM records WHERE run_id=?", (result["run_id"],)).fetchall()
    # Check the post-transform state as well as final output; otherwise host-side
    # delivery sanitization could hide a worker that silently returned unmasked rows.
    assert len(rows_db) == 2 and any("_field_alias_conflicts" in evidence for _, evidence in rows_db)
    for raw in ("synthetic-owner-one", "synthetic-owner-two", "synthetic-owner-three", "fixture.writer@example.invalid"):
        assert raw not in jsonl and raw not in csv_text and raw not in repr(rows_db) and raw not in caplog.text
    assert [r["id"] for r in csv.DictReader(csv_text.splitlines())] == ["first", "second"]
    assert "[REDACTED:email]" in jsonl


def test_bundle_preview_and_plugin_delivery_view_protect_an_unselected_target(tmp_path):
    from zipfile import ZipFile

    from omnicrawler.core.models import CrawlRequest, ExtractedRecord
    from omnicrawler.plugins.plugin_broker import CapabilityBroker
    from omnicrawler.services.delivery_bundle import create_bundle, preview_bundle, verify_bundle
    from omnicrawler.services.delivery_views import DeliveryView
    from omnicrawler.state import StateStore

    db = tmp_path / "source.db"
    source = "https://fixture.invalid/source"
    policy = DeliveryPrivacy(enabled=True, rules={("private_code",): "remove"})
    view = DeliveryView("public-only", ("id", "old_code"))
    raw = {"id": "visible", "private_code": "synthetic-canonical", "old_code": {"v": "synthetic-alternative"}}
    evidence = {"_field_alias_conflicts": [{"field": "private_code", "values": {
        "private_code": raw["private_code"], "old_code": raw["old_code"]}}]}
    with StateStore(db) as state:
        rid = state.start_run("private", "private.yaml")
        state.save_records(rid, CrawlRequest(source), [ExtractedRecord(source, "one", raw, evidence=evidence)])
        state.finish_run(rid, "succeeded", {})
        broker = CapabilityBroker(permissions={"records:read"}, system_info={}, state_store=state,
                                  run_id=rid, delivery_view=policy)
        for cap in ("records.read", "records.page"):
            row, = broker.dispatch(cap, {})["records"]
            assert row["data"] == {"id": "visible"} and "evidence" not in row
        assert "synthetic-alternative" in state.rows("SELECT data_json FROM records")[0]["data_json"]
    assert preview_bundle(db, rid, view, privacy=policy)["rows"] == [{"id": "visible"}]
    out = tmp_path / "delivery.zip"
    create_bundle(db, out, rid, view=view, privacy=policy)
    with ZipFile(out) as archive:
        assert json.loads(archive.read("records.jsonl")) == {"id": "visible"}
    assert verify_bundle(out)["ok"]
