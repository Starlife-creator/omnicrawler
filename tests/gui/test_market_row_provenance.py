"""A selected market row, not its non-unique ID, owns details and install review."""
from types import SimpleNamespace

import pytest

from omnicrawler.plugins import market_client


@pytest.fixture(params=["plugins", "templates"])
def market_row(request, tmp_path, monkeypatch, qapp):
    from omnicrawler.gui.views import plugin_market_workers, template_market
    from omnicrawler.gui.views.market import MarketView

    kind = request.param
    primary, secondary = (tmp_path / label for label in ("primary", "secondary"))
    for directory in (primary, secondary):
        directory.mkdir()
        (directory / "listing.md").write_text(directory.name + " listing", encoding="utf-8")
    sources = [{"url": str(directory), "trust": directory.name, "priority": i}
               for i, directory in enumerate((primary, secondary))]
    entries = [{
        "id": "demo", "name": directory.name, "publisher": directory.name,
        "creator_fingerprint": "creator-" + directory.name, "version": "1.0.0",
        "compatible_core": ">=0.1.0", "description_file": "listing.md",
    } for directory in (primary, secondary)]

    if kind == "plugins":
        entries[1]["permissions"] = ["records:write"]

    def catalog_at(url, trust, **kwargs):
        index = [s["url"] for s in sources].index(url)
        assert trust == sources[index]["trust"]
        return {kind: [entries[index]]}

    monkeypatch.setattr(market_client, "fetch_catalog_verified", catalog_at)
    catalog = market_client.aggregate_catalogs(sources)
    assert catalog["conflicts"] == ["demo"] and len(catalog[kind]) == 2
    if kind == "plugins":
        view = MarketView(project_root=tmp_path)
        view._catalog_url = str(primary)
        view._catalog_sources = sources
        listing = plugin_market_workers._ListingWorker
        install = plugin_market_workers._InstallWorker
    else:
        config = SimpleNamespace(plugin_catalogs=lambda: sources)
        view = template_market.TemplateMarketView(str(primary), tmp_path, "default", app_config=config)
        listing = template_market._TemplateListingWorker
        install = template_market._TemplateInstallWorker
    # The real listing worker's work() reads our local file. Holding start gives
    # deterministic completion order. Installation is only observed at dispatch.
    listings, installs = [], []
    monkeypatch.setattr(listing, "start", lambda worker: listings.append(worker))
    monkeypatch.setattr(install, "start", lambda worker: installs.append(worker))
    return view, kind, catalog, sources, listings, installs


def test_duplicate_id_click_then_refresh_installs_selected_creator(market_row, monkeypatch):
    view, kind, catalog, sources, _listings, installs = market_row
    view._on_catalog_loaded(catalog)
    view._list.setCurrentRow(1)
    assert view._detail_name.text() == "secondary"
    selected = catalog[kind][1]
    for updates, expected_row in [(catalog[kind], 1), (list(reversed(catalog[kind])), 0)]:
        view._on_catalog_loaded({**catalog, kind: updates})
        assert view._list.currentRow() == expected_row
        assert view._detail_name.text() == "secondary"
    if kind == "plugins":
        from PySide6.QtWidgets import QMessageBox

        decisions = iter((QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes))

        def approve_selected(_parent, _title, review, _buttons, default):
            assert "secondary" in review and "records:write" in review
            assert default == QMessageBox.StandardButton.No
            return next(decisions)

        monkeypatch.setattr(QMessageBox, "question", approve_selected)
        view._install_btn.click()
        assert not installs
    view._install_btn.click()
    assert len(installs) == 1
    worker = installs[0]
    assert (worker._catalog_url, worker._trust_source, worker._expected_entry_sha256) == (
        sources[1]["url"], sources[1]["trust"], market_client.catalog_entry_identity(selected),
    )


def test_listing_reads_selected_source_and_ignores_outdated_same_id(market_row):
    view, kind, catalog, _sources, listings, _installs = market_row
    view._on_catalog_loaded(catalog)
    first = listings[-1]
    # Refresh replaces an item with the SAME ID but a different origin.
    view._on_catalog_loaded({**catalog, kind: catalog[kind][1:]})
    second = listings[-1]
    assert second is not first
    second.succeeded.emit(second.work())
    assert view._detail_listing.toPlainText() == "secondary listing"
    first.failed.emit("late failure")
    first.succeeded.emit(first.work())
    assert view._detail_listing.toPlainText() == "secondary listing"
    view._list.setCurrentRow(-1)
    second.succeeded.emit(second.work())
    assert view._selected_id is None
    assert not view._install_btn.isEnabled()
    assert view._detail_listing.toPlainText() == ""


def test_unmatched_listing_source_does_not_read_from_default(market_row):
    view, kind, catalog, _sources, listings, _installs = market_row
    from omnicrawler.gui.i18n import _

    entry = dict(catalog[kind][1], _source_index=0)
    view._on_catalog_loaded({**catalog, kind: [entry]})
    assert not listings
    assert view._detail_listing.toPlainText() == _("（功能说明加载失败）")


def test_real_local_listing_threads_show_current_row(market_row, monkeypatch, qapp):
    from PySide6.QtCore import QThread

    from omnicrawler.gui.views.plugin_market_workers import _ListingWorker
    from omnicrawler.gui.views.template_market import _TemplateListingWorker

    view, kind, catalog, _sources, _listings, _installs = market_row
    worker_class = _ListingWorker if kind == "plugins" else _TemplateListingWorker
    monkeypatch.setattr(worker_class, "start", QThread.start)
    view._on_catalog_loaded(catalog)
    view._list.setCurrentRow(1)
    workers = view.findChildren(worker_class)
    assert len(workers) == 2 and all(worker.wait(3000) for worker in workers)
    qapp.processEvents()
    assert view._detail_listing.toPlainText() == "secondary listing"


def test_same_title_rows_show_their_publishers_and_expose_full_fingerprints(market_row):
    from PySide6.QtCore import Qt

    view, kind, catalog, _sources, _listings, _installs = market_row
    shared = [dict(entry, name="Same title") for entry in catalog[kind]]
    view._on_catalog_loaded({**catalog, kind: shared})
    for index, entry in enumerate(shared):
        item = view._list.item(index)
        assert entry["publisher"] in item.text()
        assert entry["creator_fingerprint"] in item.data(Qt.ItemDataRole.AccessibleDescriptionRole)
        assert entry["creator_fingerprint"] in item.toolTip()
