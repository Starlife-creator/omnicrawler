"""Local resolution must not contact a market and must not report unknown revocations as fresh."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline_ops.preflight import run_preflight
from omnicrawler.services.offline_dependency_resolution import resolve_local_dependencies

_TRUST = str(Path(__file__).resolve().parents[3] / "configs" / "plugin_trust.pub.pem")


def _task(tmp_path, *, plugins=None, transformers=None, outputs=None):
    (tmp_path / "input.json").write_text('[{"id":"a","url":"HTTPS://EXAMPLE.COM/x#a"}]', encoding="utf-8")
    task = tmp_path / "task.json"
    config = {
        "project": {"name": "offline-resolution", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "enrich": False},
        "egress": {"enabled": False},
        "outputs": {"xlsx": False, "jsonl": True, **(outputs or {})},
        "transformers": transformers or [],
    }
    if plugins is not None:
        config["plugins"] = plugins
    task.write_text(json.dumps(config), encoding="utf-8")
    return task


def _signed_market():
    configured = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not configured:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to exercise real official market packages")
    return Path(configured).resolve()


def _install_signed(tmp_path, plugin_id):
    from omnicrawler.plugins.market_client import download_and_verify
    from omnicrawler.services.plugin_application import PluginApplicationService

    market = _signed_market()
    installed = tmp_path / "plugins_installed"
    download_and_verify(plugin_id, str(market), installed, _TRUST)
    service = PluginApplicationService(installed, _TRUST)
    grant = service.authorize_activation(service.preview_activation(plugin_id))
    return installed, grant


def _settings(tmp_path, grants):
    settings = {
        "signature_policy": "strict",
        "trust_public_key": _TRUST,
        "catalog_url": str(_signed_market()),
    }
    from omnicrawler.services.plugin_application import PluginApplicationService

    service = PluginApplicationService(tmp_path / "plugins_installed", _TRUST)
    for grant in grants:
        settings = service.enable_project_plugin(settings, grant)
    return settings


def test_builtin_only_task_has_no_market_dependency(tmp_path):
    task = _task(tmp_path, plugins={"paths": []})
    report = resolve_local_dependencies(load_config(task))
    assert report["ok"] is True and report["dependencies"] == [] and report["network_used"] is False
    assert report["revocation_freshness"]["fresh"] is False


def test_signed_ready_plugin_resolves_locally_without_network(tmp_path, monkeypatch):
    import socket

    def fail(*_args, **_kwargs):
        raise AssertionError("local resolution must not touch the network")

    for owner, method in ((socket, "getaddrinfo"), (socket.socket, "connect")):
        monkeypatch.setattr(owner, method, fail)
    installed, grant = _install_signed(tmp_path, "url-canonicalizer")
    task = _task(
        tmp_path,
        plugins=_settings(tmp_path, [grant]),
        transformers=[{"name": "url-canonicalizer", "options": {"field": "url"}}],
    )
    config = load_config(task)
    report = resolve_local_dependencies(config)
    assert report["ok"] is True
    (dep,) = report["dependencies"]
    assert (dep["kind"], dep["id"], dep["status"]) == ("plugin", "url-canonicalizer", "ready")
    assert dep["last_verified_at"]
    assert dep["revocation"] == "clear_known"
    assert report["revocation_freshness"]["fresh"] is False
    preflight = run_preflight(config)
    rows = [row for row in preflight["checks"] if row["code"] == "local_dependencies"]
    assert len(rows) == 1 and rows[0]["status"] == "ok" and preflight["ok"]


def test_missing_required_plugin_blocks_preflight(tmp_path):
    installed, grant = _install_signed(tmp_path, "url-canonicalizer")
    task = _task(
        tmp_path,
        plugins=_settings(tmp_path, [grant]),
        transformers=[{"name": "url-canonicalizer"}],
    )
    import shutil

    shutil.rmtree(installed)
    config = load_config(task)
    report = resolve_local_dependencies(config)
    assert report["ok"] is False and report["blocking"] == ["url-canonicalizer"]
    (dep,) = report["dependencies"]
    assert dep["status"] == "missing_required"
    preflight = run_preflight(config)
    rows = [row for row in preflight["checks"] if row["code"] == "local_dependencies"]
    assert rows and rows[0]["status"] == "error" and not preflight["ok"]


def test_missing_optional_exporter_warns_but_does_not_block(tmp_path):
    installed, grant = _install_signed(tmp_path, "export-jsonl")
    task = _task(
        tmp_path,
        plugins=_settings(tmp_path, [grant]),
        outputs={"plugin_exporters": ["export-jsonl"], "optional_plugin_exporters": ["export-jsonl"]},
    )
    import shutil

    shutil.rmtree(installed)
    config = load_config(task)
    report = resolve_local_dependencies(config)
    assert report["ok"] is True
    (dep,) = report["dependencies"]
    assert dep["required"] is False and dep["status"] == "missing_optional"
    preflight = run_preflight(config)
    rows = [row for row in preflight["checks"] if row["code"] == "local_dependencies"]
    assert rows and rows[0]["status"] == "warning" and preflight["ok"]


def test_known_revocation_in_cached_catalog_blocks_that_capability(tmp_path):
    import hashlib

    installed, grant = _install_signed(tmp_path, "url-canonicalizer")
    settings = _settings(tmp_path, [grant])
    catalog_url = settings["catalog_url"]
    cache = installed / ".catalog-cache" / f"catalog-{hashlib.sha256(catalog_url.encode()).hexdigest()[:24]}.json"
    cached = json.loads(cache.read_text(encoding="utf-8"))
    cached["plugins"] = [p for p in cached["plugins"] if p.get("id") != "url-canonicalizer"]
    cached["tombstones"] = [{"id": "url-canonicalizer", "version": "1.0.3", "removed_at": "2026-12-20",
                             "reason": "security advisory"}]
    cache.write_text(json.dumps(cached), encoding="utf-8")
    task = _task(tmp_path, plugins=settings, transformers=[{"name": "url-canonicalizer"}])
    config = load_config(task)
    report = resolve_local_dependencies(config)
    assert report["ok"] is False and report["blocking"] == ["url-canonicalizer"]
    (dep,) = report["dependencies"]
    assert dep["status"] == "revoked" and "security advisory" in dep["detail"]
    assert dep["revocation"] == "revoked"
    preflight = run_preflight(config)
    rows = [row for row in preflight["checks"] if row["code"] == "local_dependencies"]
    assert rows and rows[0]["status"] == "error" and not preflight["ok"]
    # Turning the startup scan off is itself stated as unknown, never as fresh.
    settings["revocation_check"] = False
    task.write_text(json.dumps({**json.loads(task.read_text(encoding="utf-8")), "plugins": settings}), encoding="utf-8")
    disabled = resolve_local_dependencies(load_config(task))
    assert disabled["dependencies"][0]["revocation"] == "unknown_offline"


def test_revoked_plugin_blocks_the_formal_run_before_fetch(tmp_path):
    import hashlib

    from omnicrawler.services.application_service import ApplicationService

    installed, grant = _install_signed(tmp_path, "url-canonicalizer")
    settings = _settings(tmp_path, [grant])
    cache = (installed / ".catalog-cache"
             / f"catalog-{hashlib.sha256(settings['catalog_url'].encode()).hexdigest()[:24]}.json")
    cached = json.loads(cache.read_text(encoding="utf-8"))
    cached["plugins"] = [p for p in cached["plugins"] if p.get("id") != "url-canonicalizer"]
    cached["tombstones"] = [{"id": "url-canonicalizer", "version": "1.0.3", "removed_at": "2026-12-20",
                             "reason": "security advisory"}]
    cache.write_text(json.dumps(cached), encoding="utf-8")
    task = _task(tmp_path, plugins=settings, transformers=[{"name": "url-canonicalizer"}])
    with pytest.raises(ValueError, match="撤销"):
        ApplicationService(task).run()
    assert not (tmp_path / "work").exists()


def test_tombstone_only_catalog_blocks_whole_id_and_only_that_id(tmp_path):
    """A real tombstones.json removes the entry; the tombstone alone must still block."""
    import hashlib

    installed, grant = _install_signed(tmp_path, "url-canonicalizer")
    settings = _settings(tmp_path, [grant])
    cache = (installed / ".catalog-cache"
             / f"catalog-{hashlib.sha256(settings['catalog_url'].encode()).hexdigest()[:24]}.json")
    cached = json.loads(cache.read_text(encoding="utf-8"))
    cached["plugins"] = [p for p in cached["plugins"] if p.get("id") != "url-canonicalizer"]
    cached["tombstones"] = [{"id": "url-canonicalizer", "removed_at": "2026-12-20", "reason": "malicious"}]
    cache.write_text(json.dumps(cached), encoding="utf-8")
    task = _task(tmp_path, plugins=settings, transformers=[{"name": "url-canonicalizer"}])
    config = load_config(task)
    report = resolve_local_dependencies(config)
    assert report["ok"] is False and report["blocking"] == ["url-canonicalizer"]
    (dep,) = report["dependencies"]
    assert dep["status"] == "revoked" and "malicious" in dep["detail"]
    # A tombstone for a different id must not block this installed plugin.
    cached["tombstones"] = [{"id": "some-other-plugin", "removed_at": "2026-12-20", "reason": "other"}]
    cache.write_text(json.dumps(cached), encoding="utf-8")
    other = resolve_local_dependencies(config)
    assert other["ok"] is True and other["dependencies"][0]["status"] == "ready"
