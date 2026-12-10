"""The same signed market entry has separate preview, compatibility, and project activation facts."""
from __future__ import annotations

import io
import json
import os
import socket
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from omnicrawler import __version__
from omnicrawler.cli._main import main
from omnicrawler.core.config import load_config
from omnicrawler.pipeline.registry import build_registry
from omnicrawler.plugins import market_client
from omnicrawler.security.egress import EgressBroker
from omnicrawler.services.market_template_trial import preview_sample, sample_preview_kind
from omnicrawler.services.plugin_application import PluginApplicationService

WEATHER = "environment/market/openmeteo-weather"
WORDPRESS = "cms/market/wordpress-rest"
WORLD_BANK = "economy/market/worldbank-indicators"
PLUGIN = "hourly-weather-rows"
HOST = Path(__file__).resolve().parents[3]


def _cli(*args, accepted=True):
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            main(["templates", *args])
        except SystemExit as exc:
            code = exc.code
        else:
            code = 0
    if not accepted:
        assert code != 0, output.getvalue()
        return output.getvalue() + errors.getvalue()
    assert code == 0, errors.getvalue()
    return json.loads(output.getvalue())


def _declared_for(ident):
    listed = _cli("list", "--query", ident)["categories"]
    (item,) = [item for values in listed.values() for item in values if item["id"] == ident]
    return item.get("required_plugins", [])


def _project_selects_processor(task):
    cfg = load_config(task)
    registry = build_registry(cfg, egress=EgressBroker(cfg))
    try:
        return PLUGIN in registry.processors
    finally:
        registry.close()


def test_signed_template_preview_install_and_project_selection_are_separate(tmp_path, monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.views.template_market import TemplateMarketView, _TemplateListingWorker

    market = Path(os.environ.get("OMNI_TEST_MARKET_ROOT", HOST.parent / "OmniCrawler-market")).resolve()
    if not (market / "catalog.json").is_file():
        pytest.skip("The public signed sibling market is needed for this acceptance")
    trust = str(HOST / "configs/plugin_trust.pub.pem")

    def forbidden(*_args, **_kwargs):
        pytest.fail("the market acceptance must not resolve or connect external hosts")

    for owner, method in ((socket, "getaddrinfo"), (socket.socket, "connect"), (socket.socket, "connect_ex")):
        monkeypatch.setattr(owner, method, forbidden)
    monkeypatch.chdir(tmp_path)
    # Read the real listing service synchronously; never open a window or leave a QThread running.
    monkeypatch.setattr(_TemplateListingWorker, "start", lambda worker: worker.succeeded.emit(worker.work()))
    app = QApplication.instance() or QApplication([])
    catalog = market_client.fetch_catalog_verified(str(market), trust)
    entries = {e["id"]: e for e in catalog["templates"]}
    current = {WEATHER: "1.1.2", WORDPRESS: "1.2.0", WORLD_BANK: "1.1.1"}
    assert {ident: entries[ident]["version"] for ident in current} == current
    settings = {
        "catalog_url": str(market), "signature_policy": "strict", "trust_public_key": trust,
        "paths": ["plugins_installed"], "enabled_market_plugins": [],
    }
    (tmp_path / "input.json").write_text("[]", encoding="utf-8")
    config = {"project": {"name": "same-signed-sample", "workspace": "work"},
              "source": {"kind": "file", "local_files": ["input.json"]},
              "egress": {"enabled": False}, "plugins": settings}
    task = tmp_path / "task.json"
    task.write_text(json.dumps(config), encoding="utf-8")
    base = tmp_path / "templates_installed"
    view = TemplateMarketView(str(market), tmp_path, trust)

    def select(ident):
        for index in range(view._list.count()):
            if view._list.item(index).data(Qt.ItemDataRole.UserRole) == ident:
                view._list.setCurrentRow(index)
                view._update_action_buttons()
                assert view._selected_id == ident
                return
        pytest.fail(f"missing signed template in GUI: {ident}")

    try:
        view._on_catalog_loaded(catalog)
        select(WEATHER)
        assert view._install_btn.isEnabled() and not view._trial_btn.isEnabled()
        assert PLUGIN in view._detail_listing.toPlainText()
        assert not _project_selects_processor(task)
        receipt = _cli("install", WEATHER, "-c", str(task), "--expect-version", "1.1.2")
        assert receipt["verified"] and receipt["version"] == current[WEATHER]
        assert market_client.verify_installed_template(base, WEATHER, trust)[0]
        select(WEATHER)
        assert view._verify_btn.isEnabled() and not view._trial_btn.isEnabled()
        assert sample_preview_kind(base / WEATHER) == "specialized" and view._trial_btn.toolTip()
        with pytest.raises(ValueError, match="专项"):
            preview_sample(base / WEATHER, entries[WEATHER], trust)
        requirement = [{"id": PLUGIN, "version": ">=1.0.1"}]
        assert _declared_for(WEATHER) == requirement
        assert not _project_selects_processor(task)

        # Installation of its real, signed dependency is still not project activation.
        plugins = tmp_path / "plugins_installed"
        entry, = (e for e in catalog["plugins"] if e["id"] == PLUGIN)
        assert entry["version"] == "1.0.1"
        market_client.download_and_verify(
            PLUGIN, str(market), plugins, trust, expected_entry_sha256=market_client.catalog_entry_identity(entry),
        )
        assert market_client.verify_installed(plugins, PLUGIN, trust)[0]
        assert not _project_selects_processor(task)
        service = PluginApplicationService(plugins, trust)
        activation = service.authorize_activation(service.preview_activation(PLUGIN))
        assert activation.artifact_sha256 == entry["package_manifest_sha256"]
        config["plugins"] = service.enable_project_plugin(settings, activation)
        task.write_text(json.dumps(config), encoding="utf-8")
        assert _project_selects_processor(task) and _declared_for(WEATHER) == requirement
        select(WEATHER)
        assert not view._trial_btn.isEnabled()  # activation doesn't turn a specialist fixture into a builtin one

        # A genuinely previewable public package, using the very same GUI and verification service.
        _cli("install", WORDPRESS, "-c", str(task), "--expect-version", "1.2.0")
        select(WORDPRESS)
        assert view._verify_btn.isEnabled() and view._trial_btn.isEnabled()
        assert sample_preview_kind(base / WORDPRESS) == "builtin_processor"
        _, _, sample = preview_sample(base / WORDPRESS, entries[WORDPRESS], trust)
        assert sample["ok"] and sample["actual_records"] == 2
        assert [row["title"] for row in json.loads(sample["preview"])] == ["A", "B"]

        # An existing sample/visible listing is not a promise of host compatibility.
        # Whether the signed catalog still carries an entry this host is too old for
        # depends on the running version, so the refusal is proven with the real signed
        # entry under a constraint derived from that version, never pinned to one.
        # The CLI refuses the same way in tests/unit/plugin/test_market_compatibility_runtime.py
        # (test_verified_catalog_refuses_before_payload_access).
        future = f">={int(__version__.split('.')[0]) + 1}.0.0"
        view._on_catalog_loaded({
            **catalog,
            "templates": [
                {**entry, "compatible_core": future} if entry["id"] == WORLD_BANK else entry
                for entry in catalog["templates"]
            ],
        })
        select(WORLD_BANK)
        assert not view._install_btn.isEnabled() and not view._trial_btn.isEnabled()
        detail = view._install_btn.toolTip()
        assert __version__ in detail and future in detail
    finally:
        view.close()
        app.processEvents()
