"""Exercise the real market runtime snapshot, project document and Qt selection signal."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QMessageBox, QWidget  # noqa: E402

from omnicrawler.core.config import DEFAULTS, AppConfig, deep_merge  # noqa: E402
from omnicrawler.fetching.browser_launch import resolve_browser_runtime  # noqa: E402
from omnicrawler.gui.core.config_serializer import from_yaml, load_yaml, save_yaml  # noqa: E402
from omnicrawler.gui.delegates.config_manager import ConfigManager  # noqa: E402
from omnicrawler.gui.views.market import MarketView  # noqa: E402
from omnicrawler.gui.widgets.toast import ToastManager  # noqa: E402
from omnicrawler.services.browser_kernels import KernelOption  # noqa: E402


@pytest.fixture
def gui(monkeypatch):
    app = QApplication.instance() or QApplication([])
    toast = SimpleNamespace(info=lambda *_: None, success=lambda *_: None, warning=lambda *_: None)
    monkeypatch.setattr(ToastManager, "instance", classmethod(lambda cls: toast))
    return app


def _window(path: Path | None):
    model = from_yaml("browser: {engine: playwright, channel: chrome, executable_path: stale-chrome.exe}")
    if path is not None:
        save_yaml(model, path)
    window = QWidget()
    window._config_history = SimpleNamespace(snapshot=lambda *a, **kw: None)
    window._bind_application_controllers = lambda: None
    window._settings = SimpleNamespace(add_recent_file=lambda p: None)
    delegate = ConfigManager(window)
    delegate.activate_document(load_yaml(path) if path is not None else model, path)
    return window, delegate


def _selection() -> KernelOption:
    return KernelOption("selenium-firefox", "Selenium Firefox", "firefox", "system", True, "system")


def test_real_qt_selection_writes_current_project_not_runtime_snapshot(tmp_path, gui, monkeypatch):
    path = tmp_path / "user.yaml"
    window, delegate = _window(path)
    snapshot = AppConfig(tmp_path / ".transient.yaml", tmp_path,
                         deep_merge(DEFAULTS, {"plugins": {"fail_open": True}}), tmp_path)
    view = MarketView(tmp_path, app_config=snapshot, on_kernel_selected=delegate.select_browser_kernel)
    panel = view._component_manager._kernel_panel
    monkeypatch.setattr(panel, "_selected", _selection)
    monkeypatch.setattr(QMessageBox, "exec", lambda _: QMessageBox.StandardButton.Ok)
    panel._on_activate()

    browser = load_yaml(path).passthrough["browser"]
    assert (browser["engine"], browser["kernel_family"], browser["provider_id"]) == (
        "selenium", "firefox", "selenium-firefox"
    )
    assert "executable_path" not in browser and "channel" not in browser
    assert window._config.passthrough["browser"] == browser
    spec = resolve_browser_runtime({"browser": browser})
    assert (spec.driver_kind, spec.engine_family) == ("selenium", "firefox")
    assert not snapshot.path.exists() and not delegate.has_unsaved_changes()
    assert "fail_open" not in path.read_text(encoding="utf-8")


@pytest.mark.parametrize("saved", [True, False])
def test_unsaved_or_dirty_document_changes_in_memory_only(tmp_path, gui, saved):
    path = tmp_path / "user.yaml" if saved else None
    window, delegate = _window(path)
    original = path.read_bytes() if path else None
    window._config.project_name = "unrelated edit"
    delegate.select_browser_kernel(_selection())
    assert window._config.passthrough["browser"]["provider_id"] == "selenium-firefox"
    assert delegate.has_unsaved_changes()
    assert path.read_bytes() == original if path else not list(tmp_path.iterdir())


def test_pending_invalid_yaml_and_standalone_view_do_not_persist(tmp_path, gui):
    window, delegate = _window(None)
    window._yaml_editor = SimpleNamespace(has_pending_edit=lambda: True)
    delegate._flush_editor = lambda: False
    before = dict(window._config.passthrough["browser"])
    delegate.select_browser_kernel(_selection())
    view = MarketView(tmp_path)
    view._on_kernel_selected(_selection())
    assert window._config.passthrough["browser"] == before
    assert not list(tmp_path.glob("*.yaml"))


def test_kernel_pick_keeps_draft_when_another_editor_changed_disk(tmp_path, gui, monkeypatch):
    path = tmp_path / "user.yaml"
    window, delegate = _window(path)
    external = path.read_bytes() + b"\n# changed outside OmniCrawler\n"
    path.write_bytes(external)
    warnings = []
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: warnings.append(args))
    delegate.select_browser_kernel(_selection())
    assert len(warnings) == 1 and warnings[0][0] is window
    assert window._config.passthrough["browser"]["provider_id"] == "selenium-firefox"
    assert delegate.has_unsaved_changes() and path.read_bytes() == external
