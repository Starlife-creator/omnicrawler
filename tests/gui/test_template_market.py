from __future__ import annotations

import importlib.util
import json

import pytest

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None,
    reason="GUI test requires PySide6",
)


@pytest.fixture(scope="session", autouse=True)
def _qt_app():
    """整个测试会话复用同一个 QApplication（同 test_plugin_market 约定）。"""
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _make_view(tmp_path):
    from omnicrawler.gui.motion_signal import MotionSignal
    from omnicrawler.gui.views.template_market import TemplateMarketView

    MotionSignal._instance = None
    return TemplateMarketView(
        catalog_url="",
        project_root=str(tmp_path),
        trust_source=str(tmp_path / "configs" / "plugin_trust.pub.pem"),
    )


def test_view_instantiates_offline_by_default(tmp_path) -> None:
    view = _make_view(tmp_path)
    assert view._state == "offline"
    assert view._catalog is None
    assert view._list.count() == 0
    assert view._dest_root.name == "templates_installed"
    view._update_action_buttons()
    assert not view._install_btn.isEnabled()
    assert not view._uninstall_btn.isEnabled()
    assert not view._verify_btn.isEnabled()


def test_populate_lists_template_entries(tmp_path) -> None:
    view = _make_view(tmp_path)
    view._catalog = {
        "templates": [
            {"id": "generic/demo", "name": "演示模板", "version": "1.0.0"},
            {"id": "social/demo", "name": "社交模板", "version": "2.0.0"},
        ]
    }
    view._state = "ready"
    view._populate_list()
    assert view._list.count() == 2
    view._list.setCurrentRow(0)
    assert view._selected_id == "generic/demo"


def test_market_view_embeds_template_tab(tmp_path) -> None:
    from omnicrawler.gui.motion_signal import MotionSignal
    from omnicrawler.gui.views.market import MarketView
    from omnicrawler.gui.views.template_market import TemplateMarketView

    MotionSignal._instance = None
    view = MarketView(project_root=str(tmp_path))
    assert view._tabs.count() == 4
    market_pane = view._tabs.widget(0)
    assert isinstance(view._template_market, TemplateMarketView)
    assert market_pane.findChild(TemplateMarketView) is view._template_market



def test_empty_search_and_cleared_selection_disable_template_actions(tmp_path, monkeypatch) -> None:
    from omnicrawler.gui.i18n import _

    view = _make_view(tmp_path)
    # Mock installed status only. Exercise the real signed-sample display contract:
    # a built-in fixture is eligible for preview; a specialized fixture is not.
    monkeypatch.setattr(view, "_is_installed", lambda _template_id: True)
    for name, kind in (("one", "specialized"), ("two", "builtin_processor")):
        sample = view._dest_root / "generic" / name / "sample"
        sample.mkdir(parents=True)
        (sample / "fixture.json").write_text(json.dumps({
            "url": "https://example.invalid/test", "verification_kind": kind,
        }), encoding="utf-8")
        (sample / "body.txt").write_text("<h1>Example</h1>", encoding="utf-8")
        (sample / "expected.json").write_text('[{"title":"Example"}]', encoding="utf-8")
    view._state = "ready"
    view._catalog = {"templates": [
        {"id": "generic/one", "name": "Visible one", "compatible_core": ">=0.0.1"},
        {"id": "generic/two", "name": "Visible two", "compatible_core": ">=0.0.1"},
    ]}
    buttons = (view._install_btn, view._uninstall_btn, view._verify_btn, view._trial_btn)
    view._populate_list()
    view._list.setCurrentRow(1)
    view._search_edit.setText("visible")
    assert view._selected_id == "generic/two" and all(button.isEnabled() for button in buttons)

    view._search_edit.setText("no matching template")
    assert view._list.count() == 0 and view._selected_id is None
    assert view._empty_state.accessibleName() == _("没有匹配的模板")
    assert view._list.isHidden() and not view._empty_state.isHidden()
    assert not any(button.isEnabled() for button in buttons)
    assert view._detail_meta.text() == view._detail_summary.text() == view._detail_listing.toPlainText() == ""

    view._search_edit.clear()
    assert view._selected_id == "generic/one"
    assert all(button.isEnabled() for button in buttons[:-1]) and not view._trial_btn.isEnabled()
    assert not view._list.isHidden() and view._empty_state.isHidden()
    view._list.setCurrentRow(-1)
    assert view._selected_id is None
    assert not any(button.isEnabled() for button in buttons)


def test_offline_and_empty_catalogue_do_not_blame_the_search(tmp_path) -> None:
    from omnicrawler.gui.i18n import _

    view = _make_view(tmp_path)
    view._search_edit.setText("anything")
    view._on_catalog_error("offline fixture")
    assert view._empty_state.accessibleName() == _("模板目录不可用")
    view._on_catalog_loaded({"templates": []})
    assert view._empty_state.accessibleName() == _("暂无市场模板")
    assert view._selected_id is None


def test_stale_listing_is_ignored_even_when_the_same_template_returns(tmp_path, monkeypatch) -> None:
    from omnicrawler.gui.views import template_market

    class Signal:
        def connect(self, receiver):
            self.emit = receiver

    class Worker:
        def __init__(self, *args, **kwargs):
            self.succeeded, self.failed, self.finished = Signal(), Signal(), Signal()
            self.deleteLater = lambda: None
            self.start = lambda: None

    monkeypatch.setattr(template_market, "_TemplateListingWorker", Worker)
    view = _make_view(tmp_path)
    view._catalog = {"_source": str(tmp_path), "templates": [
        {"id": "generic/one", "name": "Visible one", "description_file": "listing.md"},
    ]}
    view._on_catalog_loaded(view._catalog)
    old_worker = view._listing_worker
    view._search_edit.setText("no matches")
    old_worker.succeeded.emit("stale preview before reselection")
    assert view._detail_listing.toPlainText() == ""

    view._search_edit.clear()
    new_worker = view._listing_worker
    assert new_worker is not old_worker
    new_worker.succeeded.emit("current preview")
    old_worker.failed.emit("old failure")
    old_worker.succeeded.emit("stale preview after reselection")
    assert view._detail_listing.toPlainText() == "current preview"
