"""Signed snapshots generated in a temporary directory; no publisher keys or installs."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from omnicrawler.cli import main
from omnicrawler.core import runtime_paths
from omnicrawler.plugins.identity import UserIdentity
from omnicrawler.plugins.package_manifest import (
    MAINTAINER_SIGNATURE_NAME,
    MANIFEST_NAME,
    sign_creator_package,
)
from omnicrawler.services.component_recipe import current_abi, current_architecture, current_platform

_ID = "fixture/price"
_PIN = {"id": "sample-prices", "version": "1.0.0"}
_COMPONENT = {"id": "sample-tables", "version": "2.0.0"}


def _snapshot(path, catalog, key):
    path.mkdir(exist_ok=True)
    data = json.dumps(catalog).encode()
    (path / "catalog.json").write_bytes(data)
    (path / "catalog.json.sig").write_bytes(key.sign(data))


@pytest.fixture
def example(tmp_path, monkeypatch):
    app, market, package = (tmp_path / name for name in ("app", "snapshot", "template"))
    (app / "configs").mkdir(parents=True)
    package.mkdir()
    monkeypatch.setattr(runtime_paths, "application_dir", lambda: app)
    monkeypatch.chdir(tmp_path)
    maintainer = Ed25519PrivateKey.generate()
    creator = UserIdentity("fixture", Ed25519PrivateKey.generate(), datetime.now(UTC))
    public = maintainer.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    (app / "configs/plugin_trust.pub.pem").write_bytes(public)
    template = {
        "template_version": 1,
        "template": {"id": _ID, "version": "1.0.0", "name": "Local", "min_core_version": "1.0.0",
                     "required_plugins": []},
        "project": {"name": "demo"}, "source": {"kind": "rest", "seeds": ["https://sample.invalid/"]},
        "extract": {"mode": "json", "fields": {"sku": {"path": "sku"}, "price": {"path": "price"}}},
    }
    card = {"schema_version": 1, "problem": "Compare prices", "inputs": "rows", "outputs": "table",
            "output_fields": {"sku": "string", "price": "number"}, "permissions": "none", "offline": "sample",
            "components": "Optional tables", "host_version": ">=1.0.0", "limitations": "Not a live run"}
    scenario = {"schema_version": 1, "scenario_card": card, "business_key": ["sku"],
                "required_columns": ["sku", "price"],
                "routes": [{"id": "basic", "plugins": [], "components": []},
                           {"id": "enhanced", "plugins": [_PIN], "components": [_COMPONENT]}]}
    plugin = {**_PIN, "compatible_core": ">=1.0.0", "requires_components": ["data.tables"],
              "package_manifest_sha256": "4" * 64}
    component = {**_COMPONENT, "platforms": [current_platform()], "architectures": [current_architecture()],
                 "python_abi": [current_abi()], "kind": "data", "recipe_digest": "3" * 64,
                 "artifact_selection_version": 1, "provides": ["data.tables"],
                 "artifacts": [{"url": "https://sample.invalid/rows.txt", "sha256": "5" * 64, "size": 1}]}
    catalog = {"schema_version": 1, "sequence": 10, "trust_model": "dual-rail-ed25519",
               "plugins": [plugin], "components": [component]}
    _snapshot(app / "market", {**catalog, "sequence": 9, "templates": []}, maintainer)

    def seal(*, mismatch=False):
        (package / "template.yaml").write_text(yaml.safe_dump(template), encoding="utf8")
        if scenario:
            (package / "scenario.v1.json").write_text(json.dumps(scenario), encoding="utf8")
        signed = sign_creator_package(package, package_type="template", package_id=_ID, version="1.0.0", identity=creator)
        (package / MAINTAINER_SIGNATURE_NAME).write_bytes(maintainer.sign((package / MANIFEST_NAME).read_bytes()))
        entry = {"id": _ID, "version": "1.0.0", "compatible_core": ">=1.0.0",
                 "creator_fingerprint": signed.creator.key_fingerprint,
                 "package_manifest_sha256": "0" * 64 if mismatch else signed.manifest_sha256}
        catalog["templates"] = [entry]
        _snapshot(market, catalog, maintainer)
        return market, package

    return seal, catalog, scenario, template


def _readback(root: Path):
    return {str(p.relative_to(root)): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in root.rglob("*") if p.is_file()}


def test_signed_preview_cli_is_read_only_and_does_not_change_recommendations(example, capsys, monkeypatch, tmp_path):
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected network, activation, policy or project access")

    monkeypatch.setattr("socket.getaddrinfo", unexpected)
    monkeypatch.setattr("socket.socket.connect", unexpected)
    seal, doc, _, _ = example
    doc["components"] = []
    market, package = seal()
    default = ["templates", "recommend", "https://sample.invalid/"]
    main(default)
    baseline = capsys.readouterr().out
    previous = _readback(tmp_path)
    with monkeypatch.context() as isolated:
        for target in (
            "core.config.load_config", "plugins.catalog_trust.save_cached_catalog",
            "plugins.market_client.download_template_and_verify", "plugins.market_client.download_and_verify",
            "services.component_install.install_catalog_recipe", "services.component_market_inventory.market_receipts",
            "plugins.plugin_dependency_check.plugin_dependency_status", "templates.recipe_engine.compose_recipe",
        ):
            isolated.setattr("omnicrawler." + target, unexpected)
        main(["templates", "scenario-preview", str(market), str(package)])
    report = json.loads(capsys.readouterr().out)
    assert report["problem"] == "Compare prices" and report["business_key"] == ["sku"]
    assert report["runtime_available"] is None and report["scope"] == "signed_snapshot_only"
    simple, enhanced = report["routes"]
    assert simple["status"] == "compatible" and enhanced["status"] == "missing"
    assert enhanced["components"][0]["id"] == "sample-tables"
    assert enhanced["components"][0]["version"] == "2.0.0"
    assert _readback(tmp_path) == previous
    main(default)
    assert capsys.readouterr().out == baseline


@pytest.mark.parametrize(("field", "status"), [
    ("complete", "compatible"), ("plugin_gone", "missing"), ("other_version", "missing"),
    ("unknown_core", "unknown"), ("old_catalog", "unknown"), ("matrix_unknown", "unknown"),
    ("newer_core", "incompatible"), ("unsupported_abi", "incompatible"), ("revoked", "incompatible"),
    ("no_provider", "unknown"),
])
def test_declaration_only(example, field, status):
    from omnicrawler.services.scenario_preview import preview_scenario

    seal, doc, _, _ = example
    plugin, component = doc["plugins"][0], doc["components"][0]
    if field == "plugin_gone":
        doc["plugins"] = []
    if field == "other_version":
        plugin["version"] = "1.0.1"
    if field == "unknown_core":
        del plugin["compatible_core"]
    if field == "old_catalog":
        del doc["components"]
    if field == "matrix_unknown":
        del component["artifact_selection_version"]
    if field == "newer_core":
        plugin["compatible_core"] = ">=999.0.0"
    if field == "unsupported_abi":
        component["python_abi"] = ["cp999"]
    if field == "revoked":
        doc["tombstones"] = [{"id": plugin["id"]}]
    if field == "no_provider":
        component["provides"] = []
    report = preview_scenario(*seal())
    assert [route["status"] for route in report["routes"]] == ["compatible", status]
    assert report["runtime_available"] is None


@pytest.mark.parametrize("case", [
    "unsigned", "catalog", "template", "without_scenario", "manifest", "creator", "maintainer", "mixed",
    "stale", "ambiguity", "wrong_id", "budget", "template_dependency", "path", "range", "no_fields",
    "extra_routes", "oversized", "reused_id", "unindexed", "wrong_host", "missing_column", "unsigned_catalog",
    "different_baseline", "missing_catalog_sig", "conflicting_card", "missing_template_declaration",
    "extra_pins", "missing_creator", "no_maintainer", "template_revoked",
])
def test_signed_scenario_rejects_ambiguous_or_unbound_inputs(example, case):
    from omnicrawler.services.scenario_preview import preview_scenario

    seal, doc, scenario, template = example
    route = scenario["routes"][1]
    if case == "without_scenario":
        scenario.clear()
    if case == "wrong_id":
        template["template"]["id"] = "fixture/other"
    if case == "stale":
        doc["sequence"] = 8
    if case == "different_baseline":
        doc["sequence"] = 9
    if case == "missing_template_declaration":
        del template["template"]["required_plugins"]
    if case == "wrong_host":
        scenario["scenario_card"]["host_version"] = ">=500.0.0"
    if case == "missing_column":
        del template["extract"]["fields"]["price"]
    if case == "conflicting_card":
        template["template"]["scenario_card"] = {"problem": "Different"}
    if case == "ambiguity":
        doc["components"].append(dict(doc["components"][0]))
    if case == "template_dependency":
        template["template"]["required_plugins"] = [{"id": "another-plugin", "version": "==1.0.0"}]
    if case == "budget":
        route["max_requests"] = 400
    if case == "path":
        route["plugins"] = [{"id": "file/path", "version": "1.0.0"}]
    if case == "range":
        route["components"] = [{**_COMPONENT, "version": ">=2.0.0"}]
    if case == "no_fields":
        scenario["required_columns"] = ["price"]
    if case == "extra_routes":
        scenario["routes"] = [{**route, "id": f"route{i}"} for i in range(9)]
    if case == "oversized":
        scenario["scenario_card"]["problem"] = "x" * 65536
    if case == "reused_id":
        route["id"] = "basic"
    if case == "extra_pins":
        route["plugins"] = [{**_PIN, "id": f"sample{i}"} for i in range(17)]
    if case == "template_revoked":
        doc["tombstones"] = [{"id": _ID}]
    if case == "unindexed":
        route["plugins"] = [_PIN, _PIN]
    market, package = seal(mismatch=case == "mixed")
    if case == "missing_creator":
        (package / "package.manifest.creator.sig").unlink()
    if case == "no_maintainer":
        (package / MAINTAINER_SIGNATURE_NAME).unlink()
    if case == "missing_catalog_sig":
        (market / "catalog.json.sig").unlink()
    for key, path in {"catalog": market / "catalog.json", "template": package / "template.yaml",
                      "unsigned_catalog": market / "catalog.json.sig",
                      "manifest": package / MANIFEST_NAME, "creator": package / "package.manifest.creator.sig",
                      "maintainer": package / MAINTAINER_SIGNATURE_NAME, "unsigned": package / "scenario.v1.json"}.items():
        if case == key:
            path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError, match="场景"):
        preview_scenario(market, package)


def test_does_not_parse_a_replaced_scenario_after_verification(example, monkeypatch):
    from omnicrawler.services import scenario_snapshot
    from omnicrawler.services.scenario_preview import preview_scenario

    seal, _, _, _ = example
    market, package = seal()
    verify = scenario_snapshot.verify_package

    def replace(*args, **kwargs):
        checked = verify(*args, **kwargs)
        file = package / "scenario.v1.json"
        file.write_bytes(file.read_bytes().replace(b"Compare prices", b"Compare offers"))
        return checked

    monkeypatch.setattr(scenario_snapshot, "verify_package", replace)
    with pytest.raises(ValueError, match="场景"):
        preview_scenario(market, package)


def test_no_unsigned_fallback_or_package_visit_on_wrong_snapshot(example, monkeypatch):
    from omnicrawler.services import scenario_snapshot
    from omnicrawler.services.scenario_preview import preview_scenario

    seal, _, _, _ = example
    market, package = seal()
    raw = (market / "catalog.json").read_bytes()
    (market / "catalog.json.sig").write_bytes(Ed25519PrivateKey.generate().sign(raw))
    monkeypatch.setattr(scenario_snapshot, "verify_package", lambda *a, **kw: pytest.fail("package opened"))
    with pytest.raises(ValueError, match="场景"):
        preview_scenario(market, package)


def test_no_catalog_dependencies_opened_as_paths(example, tmp_path, monkeypatch):
    from omnicrawler.services.scenario_preview import preview_scenario

    seal, doc, _, _ = example
    forbidden = tmp_path / "not-an-input"
    doc["plugins"][0]["source_base"] = "https://sample.invalid/"
    doc["components"][0]["recipe_file"] = str(forbidden)
    market, package = seal()
    original = Path.open

    def guard(self, *args, **kwargs):
        assert self != forbidden
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guard)
    assert preview_scenario(market, package)["routes"][1]["status"] == "compatible"
