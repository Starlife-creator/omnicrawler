from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize("entry", ["save", "save_as_same_path", "dependency_patch"])
def test_bound_task_save_does_not_overwrite_external_revision(
    tmp_path: Path, monkeypatch, entry: str,
) -> None:
    qt = pytest.importorskip("PySide6.QtWidgets")
    from omnicrawler.gui.core.config_serializer import load_yaml
    from omnicrawler.gui.delegates.config_manager import ConfigManager
    from omnicrawler.gui.widgets.toast import ToastManager

    app = qt.QApplication.instance() or qt.QApplication([])
    window = qt.QWidget()
    window._project_root = tmp_path
    window._autosave = None
    window._yaml_editor = Mock()
    window._yaml_editor.has_pending_edit.return_value = False
    window._config_history = Mock()
    window._settings = Mock()
    window._bind_application_controllers = Mock()
    path = tmp_path / "task.yaml"
    original = "project: {name: Before, workspace: work}\n"
    external = "project: {name: External, workspace: work}\n"
    path.write_text(original, encoding="utf-8")
    manager = ConfigManager(window)
    error = Mock()
    monkeypatch.setattr(qt.QMessageBox, "critical", error)
    monkeypatch.setattr(qt.QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
    monkeypatch.setattr(ToastManager, "instance", lambda: Mock())
    try:
        manager.activate_document(load_yaml(path), path)
        window._config.project_name = "Desktop draft"
        path.write_text(external, encoding="utf-8")
        if entry == "save_as_same_path":
            assert manager.save_config_as() is False
        elif entry == "dependency_patch":
            assert manager.persist_dependency_patch({"mirrors": {"enabled": True}}) is False
            assert window._config.passthrough["mirrors"]["enabled"] is True
        else:
            assert manager.save_config() is False
        assert path.read_text(encoding="utf-8") == external
        assert manager.has_unsaved_changes()
        window._config_history.snapshot.assert_not_called()
        error.assert_called_once()

        manager.activate_document(load_yaml(path), path)
        window._config.project_name = "Accepted edit"
        assert manager.save_config() is True
        assert load_yaml(path).project_name == "Accepted edit"
        assert manager.save_config() is True  # Our previous write becomes the new baseline.
    finally:
        window.close()
        app.processEvents()
