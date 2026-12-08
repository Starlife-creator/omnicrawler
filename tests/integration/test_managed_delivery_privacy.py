"""Exercise host redaction through a real task, exported files, and sharing."""

from __future__ import annotations

import csv
import json
import sqlite3
from collections import Counter
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook

from omnicrawler.core.credentials import resolve_secret_refs
from omnicrawler.plugins.plugin_broker import CapabilityBroker
from omnicrawler.plugins.plugin_broker_contracts import CapabilityError
from omnicrawler.quality.delivery_privacy import DeliveryPrivacy, delivery_privacy
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.delivery_bundle import create_bundle, preview_bundle, verify_bundle
from omnicrawler.services.delivery_views import DeliveryView


def test_managed_delivery_redacts_rows_and_evidence_and_preserves_raw_state(tmp_path, monkeypatch):
    donor = "fixture.reader@example.invalid"
    confidential = "Policy-only detail"
    config = tmp_path / "task.yaml"
    source = tmp_path / "source.json"
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")
    source.write_text(json.dumps([{
        "id": "00007",
        "contact": {"email": donor, "consent": False, "amount": 0, "optional": None, "internal_note": confidential},
        "story": f"Original contact {donor}",
    }]), encoding="utf-8")
    config.write_text(json.dumps({
        "project": {"name": "Privacy", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]",
                    "fields": {name: {"path": name} for name in ("id", "contact", "story")}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": True,
                    "privacy": {"rules": [{"path": ["contact", "internal_note"], "action": "remove"}]}},
    }), encoding="utf-8")
    app = ApplicationService(config)
    outcome = app.run()
    assert (outcome["status"], outcome["records"]) == ("succeeded", 1)
    output = tmp_path / "work" / "output"
    database = tmp_path / "work" / "state.sqlite3"
    text = (output / "records.jsonl").read_text(encoding="utf-8")
    assert donor not in text and confidential not in text
    row = json.loads(text)
    expected = {
        "id": "00007", "contact": {"email": "[REDACTED:email]", "consent": False, "amount": 0, "optional": None},
        "story": "Original contact [REDACTED:email]",
    }
    assert row["data"] == expected
    assert row["evidence"]["contact"]["raw_value"]["email"] == "[REDACTED:email]"
    with sqlite3.connect(database) as connection:
        data, evidence = connection.execute("SELECT data_json,evidence_json FROM records").fetchone()
    assert donor in data and donor in evidence and confidential in data

    with (output / "records.csv").open(encoding="utf-8-sig", newline="") as stream:
        csv_row = next(csv.DictReader(stream))
    assert (csv_row["id"], csv_row["contact.email"]) == ("00007", "[REDACTED:email]")
    workbook = load_workbook(output / "extraction_results.xlsx", read_only=True)
    try:
        headers, values = iter(workbook.active.values)
        assert dict(zip(headers, values, strict=True))["contact.email"] == "[REDACTED:email]"
    finally:
        workbook.close()

    policy = delivery_privacy(app._ensure_config(), sharing=True)
    view = DeliveryView("Safe", ("id", "contact", "story"))
    run_id = outcome["run_id"]
    preview = preview_bundle(database, run_id, view, privacy=policy)
    bundle = tmp_path / "safe.zip"
    create_bundle(database, bundle, run_id, view=view, privacy=policy)
    with ZipFile(bundle) as archive:
        assert json.loads(archive.read("records.jsonl")) == preview["rows"][0] == expected
    assert verify_bundle(bundle)["privacy"]["policy_sha256"] == policy.fingerprint()

    (tmp_path / "profile.json").write_text('{"action":"mask"}', encoding="utf-8")
    refreshed = app.export(run_id)
    refreshed_row = json.loads((output / "records.jsonl").read_text(encoding="utf-8"))
    assert refreshed_row["data"]["contact"]["email"].startswith("fi*")
    assert refreshed["privacy"]["policy_sha256"] != policy.fingerprint()


def test_broker_projects_export_rows_while_validation_keeps_originals():
    address = "fixture.reader@example.invalid"

    class Rows:
        def rows(self, _sql, _params):
            return [{"rowid": 1, "record_id": "one", "source_url": "https://example.invalid/",
                     "data_json": json.dumps({"email": address})}]

    policy = DeliveryPrivacy(enabled=True)
    common = dict(permissions={"records:read"}, system_info={}, state_store=Rows(),
                  run_id="one", privacy_provider=lambda: policy)
    delivery = CapabilityBroker(**common, delivery_view=policy)
    validation = CapabilityBroker(**common)
    assert delivery.dispatch("records.page", {})["records"][0]["data"] == {"email": "[REDACTED:email]"}
    assert validation.dispatch("records.page", {})["records"][0]["data"] == {"email": address}
    safe = validation.dispatch("privacy.redact", {"data": {"email": address}, "evidence": {"raw": address}})
    assert safe["data"]["email"] == safe["evidence"]["raw"] == "[REDACTED:email]"


def test_alias_scope_and_type_options_are_part_of_policy_receipt():
    value = {"email": "fixture.reader@example.invalid", "order_id": "00007", "amount": 0}
    first = DeliveryPrivacy(enabled=True, action="alias", scope="first", alias_key=b"sample")
    second = DeliveryPrivacy(enabled=True, action="alias", scope="second", alias_key=b"sample")
    one, _ = first.record(value, {}, Counter())
    assert one["email"].startswith("alias:")
    assert one == first.sanitize(value)
    assert one["email"] != second.sanitize(value)["email"]
    assert first.fingerprint() != second.fingerprint()
    assert one["order_id"] == "00007" and one["amount"] == 0


def test_task_and_plugin_cannot_resolve_the_host_alias_key():
    reserved_ref = "delivery-privacy-alias-key"
    with pytest.raises(ValueError, match="宿主凭据"):
        resolve_secret_refs({"header": f"secret://{reserved_ref}"})

    broker = CapabilityBroker(
        permissions={"secrets:read"}, system_info={},
        secrets_allowlist=(reserved_ref,), secret_resolver=lambda _: "fixture",
    )
    with pytest.raises(CapabilityError, match="白名单"):
        broker.dispatch("secrets.get", {"ref": reserved_ref})


def test_keep_rule_preserves_identifier_and_still_cleans_structured_credentials():
    policy = DeliveryPrivacy(enabled=True, rules={("supplier",): "keep"})
    result = policy.sanitize({"supplier": {
        "id": "13800138000",
        "credentials": {"password": "synthetic"},
        "url": "https://example.invalid/data?api_key=fixture-key",
    }})
    assert result["supplier"]["id"] == "13800138000"
    assert result["supplier"]["credentials"]["password"] == "[REDACTED:secret_token]"
    assert "fixture-key" not in result["supplier"]["url"]


def test_removed_subtree_values_are_scrubbed_from_unstructured_evidence():
    policy = DeliveryPrivacy(enabled=True, rules={("private",): "remove"})
    data, evidence = policy.record(
        {"id": "00007", "private": {"notes": ["Policy-only detail"]}},
        {"copied_text": "Original: Policy-only detail"},
        Counter(),
    )
    assert data == {"id": "00007"}
    assert evidence == {"copied_text": "Original: "}
