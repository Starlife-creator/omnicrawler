from pathlib import Path

import pytest

from omnicrawler.gui.core.local_installation import remove_installed_tree
from omnicrawler.gui.views.market_aggregation import catalog_connectivity


def test_failed_market_detach_preserves_installation(tmp_path, monkeypatch):
    root = tmp_path / "installed"
    target = root / "demo"
    target.mkdir(parents=True)
    payload = target / "fixture.txt"
    payload.write_text("retained", encoding="utf-8")
    original = Path.rename

    def deny_rename(self, destination):
        if self == target:
            raise PermissionError("fixture locked")
        return original(self, destination)

    monkeypatch.setattr(Path, "rename", deny_rename)
    with pytest.raises(PermissionError, match="fixture locked"):
        remove_installed_tree(root, target)
    assert payload.read_text(encoding="utf-8") == "retained"


def test_market_detach_removes_only_the_selected_installation(tmp_path):
    root = tmp_path / "installed"
    first = root / "first"
    second = root / "second"
    for target in (first, second):
        target.mkdir(parents=True)
        (target / "demo.txt").write_text(target.name, encoding="utf-8")
    assert remove_installed_tree(root, first) is None
    assert not first.exists() and (second / "demo.txt").read_text(encoding="utf-8") == "second"


def test_market_status_distinguishes_online_partial_snapshot_and_offline():
    network = {"url": "https://example.invalid/index", "ok": True}
    broken = {"url": "https://broken.example.invalid", "ok": False}
    bundled = {"url": "/fixture/market", "ok": True}
    assert catalog_connectivity({"sources": [network]}) == ("online", network["url"])
    assert catalog_connectivity({"sources": [network, broken]}) == ("partial", network["url"])
    assert catalog_connectivity({"sources": [broken, bundled]}) == ("snapshot", bundled["url"])
    assert catalog_connectivity({"sources": [broken]}) == ("offline", "")


def test_selected_market_source_and_identity_are_preserved(monkeypatch):
    from omnicrawler.gui.views.market_aggregation import selected_install_source
    from omnicrawler.plugins import market_client

    first = "https://mirror.example.invalid/index?token=fixture-one"
    second = "https://mirror.example.invalid/index?token=fixture-two"
    sources = [{"url": first, "trust": "fixture-1"}, {"url": second, "trust": "fixture-2"}]
    entry = {"id": "fixture", "version": "1.0", "creator_fingerprint": "fixture"}

    def fetch(url, trust, **kwargs):
        if url == first:
            raise ValueError("fixture failed")
        return {"plugins": [entry]}

    monkeypatch.setattr(market_client, "fetch_catalog_verified", fetch)
    catalog = market_client.aggregate_catalogs(sources)
    selected = catalog["plugins"][0]
    assert selected_install_source(catalog, selected, sources, first, "default") == (
        second, "fixture-2", market_client.catalog_entry_identity(entry),
    )
    with pytest.raises(ValueError, match="verified catalog"):
        selected_install_source(catalog, {**selected, "_source": first, "_source_index": 0}, sources, first, "default")
    assert market_client.catalog_entry_identity(entry) != market_client.catalog_entry_identity({**entry, "version": "2"})


def test_scope_diff_flags_new_domains_and_mode():
    from omnicrawler.gui.views.plugin_market_logic import _permission_diff_text, _scope_diff

    old = {"permissions": ["network:scoped"], "domains": ["One.example.invalid."]}
    equivalent = {"permissions": ["network:scoped"], "domains": ["one.example.invalid"]}
    assert _scope_diff(old, equivalent) == {"added": [], "removed": []}
    proposed = {**equivalent, "domains": ["one.example.invalid", "two.example.invalid"], "execution_mode": "in_process"}
    diff = _scope_diff(old, proposed)
    assert diff["added"] == []
    assert diff["added_domains"] == ["two.example.invalid"]
    assert diff["mode"] == ["subprocess", "in_process"]
    assert "two.example.invalid" in _permission_diff_text(diff)
    assert _scope_diff(None, equivalent)["unknown"]
