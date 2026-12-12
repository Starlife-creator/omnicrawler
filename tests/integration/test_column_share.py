"""An explicit one-row v3 share never republishes an older delivery or leaks its context."""
from __future__ import annotations

import csv
import hashlib
import json
from zipfile import ZipFile

import pytest

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.quality.delivery_privacy import delivery_privacy
from omnicrawler.services import delivery_bundle
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state.state_store import StateStore

from .test_column_preview import digest, prepare, snapshot
from .test_column_revisions import _cell, _invoke, _original, _read, _show


@pytest.fixture(autouse=True)
def profile(tmp_path, monkeypatch):
    path = tmp_path / "privacy.json"
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: path)
    return path


def _sample(tmp, capsys, *, sku="001", privacy=None, protected_alias=False):
    source = tmp / "input.json"
    source.write_text(json.dumps([
        {"sku": sku, "old": "orig", "new": "modified", "label": "HIDDEN-CONTEXT",
         "extra": "https://example.invalid/path?token=TEST-CREDENTIAL"},
        {"sku": "002", "old": "other", "new": "SIBLING", "label": "not-selected"},
    ]), encoding="utf-8")
    config = tmp / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "local share", "task_id": "share-one", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "deduplicate_by": ["sku"], "fields": {
            "sku": "sku", "price": "old", "label": "label", "extra": "extra",
            **({"hidden_sku": {"path": "$.sku", "sensitive_type": "email"}} if protected_alias else {}),
        }},
        "updates": {"enabled": True, "identity_fields": ["sku"]},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False, "privacy": privacy},
    }), encoding="utf-8")
    run = ApplicationService(config).run()
    assert run["status"] == "succeeded"
    f = {"config": config, "db": tmp / "work" / "state.sqlite3", "run": run["run_id"]}
    f["ids"] = {json.loads(data)["sku"]: rid for rid, data in _read(f, "SELECT record_id,data_json FROM records")}
    args = _cell(f, key=sku)
    source.unlink()  # an offline handoff must use the confirmed raw object, never today's input
    revision = _invoke(f, args, capsys)["revision_id"]
    return f, args, revision


def _share(f, args, revision, target, capsys, fields=("sku", "price")):
    capsys.readouterr()
    main(["delivery", "column-share", "-c", str(f["config"]), "--run-id", args["run_id"],
          "--record-id", args["record_id"], "--revision", revision,
          *[part for name in fields for part in ("--field", name)], "-o", str(target)])
    return json.loads(capsys.readouterr().out)


def _members(target):
    with ZipFile(target) as bundle:
        assert sorted(bundle.namelist()) == ["datapackage.json", "records.jsonl"]
        manifest = bundle.read("datapackage.json")
        data = bundle.read("records.jsonl")
    return manifest, data


def test_one_real_correction_works_offline_without_rewriting_old_receipts(tmp_path, capsys):
    f, args, revision = _sample(tmp_path, capsys)
    old = tmp_path / "ordinary.zip"
    main(["delivery", "create", "-c", str(f["config"]), "--run-id", f["run"], "--field", "sku",
          "--field", "price", "-o", str(old)])
    assert any(json.loads(line) == {"sku": "001", "price": "orig"} for line in _members(old)[1].splitlines())
    raw_output = f["db"].parent / "output"
    source_rows = [json.loads(line)["data"] for line in (raw_output / "records.jsonl").read_text(encoding="utf8").splitlines()]
    assert next(r for r in source_rows if r["sku"] == "001")["price"] == "orig"
    with (raw_output / "records.csv").open(encoding="utf-8-sig", newline="") as stream:
        assert next(row for row in csv.DictReader(stream) if row["sku"] == "001")["price"] == "orig"
    with StateStore(f["db"]) as state:
        state.edit_record(args["record_id"], "label", "new private annotation")
    before = snapshot(tmp_path)
    original = _original(f)
    target = tmp_path / "corrected.zip"
    report = _share(f, args, revision, target, capsys)
    assert report["revision_id"] == revision and report["base_changed_unrelated"] is True
    assert report["archive_sha256"] == digest(target)
    manifest, data = _members(target)
    assert data == b'{"sku":"001","price":"modified"}' + b"\n"
    assert report["records_sha256"] == hashlib.sha256(data).hexdigest()
    assert json.loads(manifest)["profile"] == "omnicrawler-delivery-v3"
    for marker in ("orig", "HIDDEN-CONTEXT", "new private annotation", "SIBLING", "example.invalid", "file://",
                   str(tmp_path), "https://", "TEST-CREDENTIAL", args["confirm"], args["record_id"], revision):
        assert marker not in manifest.decode() + data.decode()
    assert all(value not in json.dumps(report) for value in ("orig", "modified", "HIDDEN-CONTEXT", "TEST-CREDENTIAL"))
    check = delivery_bundle.verify_bundle(target)
    assert check["ok"] and not check["authenticity_verified"] and check["resource"]["rows"] == 1
    assert _show(f, args, revision, capsys)["after"] == "modified"
    assert _original(f) == original
    assert snapshot(tmp_path) == {**before, target.name: digest(target)}


@pytest.mark.parametrize(("key", "expected"), [('1', False), ("true", 0), ('"1"', None)])
def test_explicit_target_only_keeps_scalar_type(tmp_path, capsys, key, expected):
    f = prepare(tmp_path)
    args = _cell(f, field="extra", key=key)
    revision = _invoke(f, args, capsys)["revision_id"]
    target = tmp_path / "new-column.zip"
    _share(f, args, revision, target, capsys, ["extra"])
    row = json.loads(_members(target)[1])
    assert set(row) == {"extra"} and json.dumps(row["extra"]) == json.dumps(expected)


@pytest.mark.parametrize("scope", ["profile", "task"])
def test_real_share_policy_is_used_for_explicit_key(tmp_path, capsys, profile, scope):
    key = "fixture.user@example.invalid" if scope == "profile" else "PUBLIC-FIXTURE-123"
    privacy = {"rules": [{"path": ["sku"], "action": "mask"}]} if scope == "task" else None
    f, args, revision = _sample(tmp_path, capsys, sku=key, privacy=privacy)
    profile.write_text('{"enabled":true,"action":"mask"}', encoding="utf-8")
    package = tmp_path / "masked.zip"
    _share(f, args, revision, package, capsys)
    manifest, data = _members(package)
    assert key not in (manifest + data).decode()
    row = json.loads(data)
    assert row["price"] == "modified" and "*" in row["sku"]
    policy = delivery_privacy(load_config(f["config"]), sharing=True)
    assert json.loads(manifest)["privacy"]["policy_sha256"] == policy.fingerprint()
    assert delivery_bundle.verify_bundle(package)["privacy"]["counts"]


def test_masking_one_key_cannot_exempt_another_protected_alias(tmp_path, capsys):
    privacy = {"rules": [{"path": ["sku"], "action": "mask"}]}
    f, args, revision = _sample(tmp_path, capsys, sku="PRIVATE-SKU", privacy=privacy, protected_alias=True)
    package = tmp_path / "refused.zip"
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit) as err:
        _share(f, args, revision, package, capsys)
    assert err.value.code != 0 and snapshot(tmp_path) == before
    _share(f, args, revision, package, capsys, ["price"])
    manifest, data = _members(package)
    assert json.loads(data) == {"price": "modified"}
    assert "PRIVATE-SKU" not in (manifest + data).decode()


@pytest.mark.parametrize("sku", ["https://example.invalid/source", r"C:\fixture\source"])
def test_never_embed_a_source_address_as_a_key(tmp_path, capsys, sku):
    f, args, revision = _sample(tmp_path, capsys, sku=sku)
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit) as err:
        _share(f, args, revision, tmp_path / "refused.zip", capsys)
    assert err.value.code != 0 and snapshot(tmp_path) == before


@pytest.mark.parametrize("problem", [
    "unconfirmed", "wrong_run", "wrong_record", "existing", "missing_target", "extra_field", "duplicate",
    "no_fields", "expired", "manual_target", "off", "bad_profile",
])
def test_share_must_not_fallback_to_ordinary_export(tmp_path, capsys, profile, problem):
    f, args, revision = _sample(tmp_path, capsys)
    target = tmp_path / "new.zip"
    fields = ["sku", "price"]
    if problem == "unconfirmed":
        revision = args["confirm"]
    elif problem == "wrong_run":
        args["run_id"] = "0" * 32
    elif problem == "wrong_record":
        args["record_id"] = f["ids"]["002"]
    elif problem == "existing":
        target.write_bytes(b"do not replace")
    elif problem == "missing_target":
        fields = ["sku"]
    elif problem == "extra_field":
        fields.append("label")
    elif problem == "duplicate":
        fields.append("price")
    elif problem == "no_fields":
        fields = []
    elif problem == "expired":
        for archive in (f["db"].parent / "raw").glob("*.json"):
            archive.unlink()
    elif problem == "manual_target":
        with StateStore(f["db"]) as state:
            state.edit_record(args["record_id"], "price", "manual target")
    elif problem == "off":
        profile.write_text('{"enabled":false}', encoding="utf-8")
    elif problem == "bad_profile":
        profile.write_text('{"enabled":"no"}', encoding="utf-8")
    before = snapshot(tmp_path)
    with pytest.raises(SystemExit) as err:
        _share(f, args, revision, target, capsys, fields)
    assert err.value.code != 0 and snapshot(tmp_path) == before


def test_disappearing_staging_cannot_replace_the_original_failure(tmp_path, monkeypatch):
    target = tmp_path / "never-published.zip"
    with pytest.raises(RuntimeError, match="original verification failure"):
        with delivery_bundle._new_delivery_target(target) as (temporary, stream):
            stream.close()
            temporary.unlink()
            # Simulate a stale positive is_file() immediately before the ownership stat.
            monkeypatch.setattr(type(temporary), "is_file", lambda path: True)
            raise RuntimeError("original verification failure")
    assert not target.exists()


@pytest.mark.parametrize("race", ["archive", "policy", "record", "target", "staging", "contents"])
def test_invalidated_after_verification_does_not_publish_or_erase_other_files(tmp_path, capsys, profile, monkeypatch, race):
    f, args, revision = _sample(tmp_path, capsys)
    target = tmp_path / "result.zip"
    verify = delivery_bundle.verify_bundle
    visited = []

    def after_verification(file):
        result = verify(file)
        visited.append(file)
        if race == "archive":
            archive = next((f["db"].parent / "raw").glob("*.json"))
            replacement = tmp_path / "replacement"
            replacement.write_bytes(archive.read_bytes())
            replacement.replace(archive)
        elif race == "policy":
            profile.write_text('{"enabled":false}', encoding="utf-8")
        elif race == "record":
            with StateStore(f["db"]) as state:
                state.edit_record(args["record_id"], "price", "edited before publish")
        elif race == "target":
            target.write_bytes(b"another writer")
        elif race == "contents":
            file.write_bytes(b"invalid after verification")
        elif race == "staging":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"another writer")
            replacement.replace(file)
        return result

    monkeypatch.setattr(delivery_bundle, "verify_bundle", after_verification)
    with pytest.raises(SystemExit) as err:
        _share(f, args, revision, target, capsys)
    assert err.value.code != 0 and len(visited) == 1
    if race == "target":
        assert target.read_bytes() == b"another writer"
    else:
        assert not target.exists()
    if race == "staging":
        assert visited[0].read_bytes() == b"another writer"
    else:
        assert not visited[0].exists()
