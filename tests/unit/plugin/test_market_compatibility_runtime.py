"""Acceptance of catalog gates and ordinary dependencies, without real targets or release keys."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.plugins import market_client
from omnicrawler.plugins.market_eligibility import catalog_compatibility
from omnicrawler.plugins.plugin_dep_roots import resolve_dependency_roots
from omnicrawler.plugins.plugin_dependency_check import plugin_dependency_status_from_dir
from omnicrawler.plugins.plugin_dependency_versions import PythonDependency
from omnicrawler.plugins.signing import generate_keypair, sign_bytes
from omnicrawler.templates.template_catalog import TemplateCatalog


@pytest.mark.parametrize(("expression", "current", "status"), [
    (">=1.3.1", "1.3.0", "incompatible"), (">=1.3.1", "1.3.1", "compatible"),
    (">=1.3.1", "1.3.1-rc.2", "incompatible"), ("^1.3.1,<2.0.0", "2.0.0", "incompatible"),
    ("~1.3.1", "1.3.4", "compatible"), (">=1.4.0,<1.3.0", "1.3.0", "blocked"),
    (">=1.bad.0", "1.3.0", "blocked"),
])
def test_gui_and_sdk_share_catalog_rules(expression, current, status):
    from omnicrawler.gui.views.plugin_market_logic import _compatibility

    entry = {"compatible_core": expression}
    assert _compatibility(entry, current) == catalog_compatibility(entry, current)
    assert catalog_compatibility(entry, current)[0] == status


@pytest.mark.parametrize(("kind", "install"), [
    ("plugins", market_client.download_and_verify), ("templates", market_client.download_template_and_verify),
])
@pytest.mark.parametrize(("extra", "expect", "error"), [
    ({"compatible_core": ">=999.0.0"}, r"999\.0\.0", ValueError),
    ({"compatible_core": ">=0.7.0", "required_capabilities": {"unknown.demo": 1}}, "能力", ValueError),
    ({"compatible_core": ">=999.0.0", "revoked": {"reason": "withdrawn"}}, "撤销|吊销|revoked|withdrawn", PermissionError),
])
def test_verified_catalog_refuses_before_payload_access(tmp_path, kind, install, extra, expect, error):
    private, public = generate_keypair()
    registry = tmp_path / "registry"
    registry.mkdir()
    raw = json.dumps({"schema_version": 1, "plugins": [], kind: [{"id": "fixture", "version": "1.0.0", **extra}]}).encode()
    (registry / "catalog.json").write_bytes(raw)
    (registry / "catalog.json.sig").write_bytes(sign_bytes(raw, private))
    target = tmp_path / "installed"
    with pytest.raises(error, match=expect):
        install("fixture", str(registry), target, public.decode() if isinstance(public, bytes) else public)
    assert not (target / "fixture").exists()


def test_installed_template_visible_but_not_rendered_after_downgrade(tmp_path):
    (tmp_path / "template.yaml").write_text(
        "template_version: 1\ntemplate: {id: future, name: Future, category: test, min_core_version: 999.0.0}\n"
        "project: {name: fixture}\nsource: {kind: local}\n", encoding="utf-8",
    )
    catalog = TemplateCatalog(tmp_path)
    assert catalog.get("future") is not None
    with pytest.raises(ValueError, match="999.0.0"):
        catalog.render("future", {})


def _dist(root: Path, name: str, version: str, module: bool) -> None:
    root.mkdir(exist_ok=True)
    meta = root / f"{name}-{version}.dist-info"
    meta.mkdir()
    (meta / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
    if module:
        pkg = root / name
        pkg.mkdir()
        (pkg / "__init__.py").write_text("raise AssertionError('inspection imported the dependency')\n")


@pytest.mark.parametrize(("installed", "ready"), [("3.17.4", True), ("6.18.0", False)])
def test_selected_import_distribution_checked_for_badge_and_worker(tmp_path, monkeypatch, installed, ready):
    from omnicrawler.gui.views.plugin_market_logic import dependency_badge

    fixture = {"name": "fixturepkg", "version": ">=3,<4"}
    wrong = tmp_path / "other"
    selected = tmp_path / "selected"
    _dist(wrong, "fixturepkg", "3.17.4", False)
    _dist(selected, "fixturepkg", installed, True)
    monkeypatch.syspath_prepend(str(selected))
    monkeypatch.syspath_prepend(str(wrong))
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "plugin.py").write_text(
        f'PLUGIN_METADATA = {{"name":"fixture","version":"1.0.0","dependencies":[{fixture!r}]}}\n'
    )
    badge = plugin_dependency_status_from_dir(plugin)
    assert badge is not None and badge.ready == ready
    worker = resolve_dependency_roots([fixture], bases=(selected,))
    assert worker.ok == ready
    if not ready:
        assert dependency_badge(badge) == "[依赖不匹配 1]"
        assert installed in worker.reason() and installed in badge.details[0]
        assert badge.requirements == ("fixturepkg>=3,<4",)
        assert not worker.roots
    else:
        assert dependency_badge(badge) == ""
        assert worker.roots == (selected,)


def test_component_private_receipt_does_not_satisfy_python_requirement(tmp_path, monkeypatch):
    # The component has real dist-info in its *private*, off-path payload.
    private = tmp_path / "private"
    _dist(private, "fixturepkg", "3.17.4", True)
    assert resolve_dependency_roots([{"name":"fixturepkg","version":">=3,<4"}]).missing == ("fixturepkg",)


def test_market_specific_dependency_forms_preserve_pip_bounds():
    assert PythonDependency("foo", "^0.2.1").requirement == "foo>=0.2.1,<0.3"
    assert PythonDependency("foo", "~1.2").requirement == "foo>=1.2,<1.3"
    assert PythonDependency("yaml", "6.0.2").requirement == "PyYAML==6.0.2"


@pytest.mark.parametrize(("constraint", "registered"), [(">=1.0.0", True), (">=999.0.0", False)])
def test_strict_loader_checks_installed_signed_package_on_current_host(tmp_path, constraint, registered):
    from datetime import UTC, datetime

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from omnicrawler.core.config import DEFAULTS, AppConfig, deep_merge
    from omnicrawler.plugins.identity import UserIdentity
    from omnicrawler.plugins.package_manifest import (
        MAINTAINER_SIGNATURE_NAME,
        MANIFEST_NAME,
        sign_creator_package,
    )
    from omnicrawler.plugins.plugins import Registry, load_local_plugins

    root = tmp_path / "plugins_installed" / "fixture"
    root.mkdir(parents=True)
    entry = root / "plugin.py"
    entry.write_text('PLUGIN_METADATA={"name":"fixture","version":"1.0.0","plugin_types":["source"]}\n'
                     'def handle(operation, payload): return {}\n', encoding="utf8")
    (root / "plugin.yaml").write_text(f'compatible_core: "{constraint}"\n', encoding="utf8")
    author = UserIdentity("fixture", Ed25519PrivateKey.generate(), datetime.now(UTC))
    sign_creator_package(root, package_type="plugin", package_id="fixture", version="1.0.0",
                         identity=author, legacy_target="plugin.py")
    private, public = generate_keypair()
    (root / MAINTAINER_SIGNATURE_NAME).write_bytes(sign_bytes((root / MANIFEST_NAME).read_bytes(), private))
    (root / "plugin.py.sig").write_bytes(sign_bytes(entry.read_bytes(), private))
    config = AppConfig(tmp_path / "task.yaml", tmp_path, deep_merge(dict(DEFAULTS), {
        "plugins": {"trust_public_key": public.decode()},
    }), tmp_path / "work")
    registry = Registry()
    args = (registry, ["plugins_installed/"], tmp_path)
    kw = {"config": config, "enabled_market_plugins": {"fixture"}, "fail_open": False}
    if registered:
        load_local_plugins(*args, **kw)
        assert "fixture" in registry.sources  # registration, not worker execution
    else:
        with pytest.raises(ValueError, match="999.0.0"):
            load_local_plugins(*args, **kw)
        assert "fixture" not in registry.sources


@pytest.mark.parametrize("valid", [True, False])
def test_bundled_module_never_becomes_ambient_or_auto_install(tmp_path, valid):
    from datetime import UTC, datetime

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from omnicrawler.core.config import DEFAULTS, AppConfig, deep_merge
    from omnicrawler.gui.views.plugin_market_logic import dependency_badge, plugin_needs_dependency_install
    from omnicrawler.plugins.identity import UserIdentity
    from omnicrawler.plugins.package_manifest import (
        MAINTAINER_SIGNATURE_NAME,
        MANIFEST_NAME,
        sign_creator_package,
    )
    from omnicrawler.plugins.plugin_dependency_check import active_plugin_dependency_issues

    root = tmp_path / "plugins_installed" / "fixture"
    group = root / "fixture_embedded" / "reader"
    group.mkdir(parents=True)
    module = group / "parser.py"  # a PEP 420 namespace, like document-workbench
    module.write_text("raise AssertionError('metadata inspection imported bundled code')\n")
    dep = {"name": "fixture_embedded", "version": "1.0.0"}
    entry = root / "plugin.py"
    entry.write_text(f'PLUGIN_METADATA={{"name":"fixture","version":"1.0.0","dependencies":[{dep!r}]}}\n')
    author = UserIdentity("fixture", Ed25519PrivateKey.generate(), datetime.now(UTC))
    sign_creator_package(root, package_type="plugin", package_id="fixture", version="1.0.0",
                         identity=author, legacy_target="plugin.py")
    private, public = generate_keypair()
    (root / MAINTAINER_SIGNATURE_NAME).write_bytes(sign_bytes((root / MANIFEST_NAME).read_bytes(), private))
    (root / "plugin.py.sig").write_bytes(sign_bytes(entry.read_bytes(), private))
    if not valid:
        module.write_text("data = 1\n")
    config = AppConfig(tmp_path / "task.yaml", tmp_path, deep_merge(dict(DEFAULTS), {
        "plugins": {"trust_public_key": public.decode(), "enabled_market_plugins": ["fixture"]},
    }), tmp_path / "work")
    status = plugin_dependency_status_from_dir(root, config=config)
    assert status and not status.ready and not status.requirements and "[依赖待核对 1]" == dependency_badge(status)
    assert not plugin_needs_dependency_install(status) and status.bundled_issues == ("fixture_embedded",)
    (issue,) = list(active_plugin_dependency_issues(config))
    assert ("已按维护者签名清单验证" in issue.reason) == valid
    assert ("未能按维护者签名确认" in issue.reason) != valid
    assert issue.bundled and not issue.requirement and "pip install" not in issue.hint
    # Display evidence never adds the signed package or arbitrary private roots to the worker.
    worker = resolve_dependency_roots([dep])
    assert not worker.ok and worker.missing == ("fixture_embedded",)


def test_record_batch_listing_requires_host_feature_at_same_version(monkeypatch):
    from omnicrawler.plugins.market_eligibility import catalog_compatibility
    from omnicrawler.plugins.plugin_broker_contracts import CAPABILITY_VERSIONS

    entry = {"compatible_core": ">=1.3.1", "required_capabilities": {"processor.record_batch": 1}}
    assert catalog_compatibility(entry, current="1.3.1")[0] == "compatible"
    monkeypatch.delitem(CAPABILITY_VERSIONS, "processor.record_batch")
    status, reason = catalog_compatibility(entry, current="1.3.1")
    assert status == "blocked"
    assert "processor.record_batch" in reason
