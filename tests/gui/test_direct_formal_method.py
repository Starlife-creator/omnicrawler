"""Direct opening/saving a method must not bind it as an editable document."""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets")
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox, QWidget

from omnicrawler.gui.core.config_model import CrawlConfig
from omnicrawler.gui.delegates.config_manager import ConfigManager
from omnicrawler.gui.main import MainWindow


def test_direct_open_and_both_save_destinations_preserve_the_method(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    method = tmp_path / "formal.yaml"
    raw = {"template": {"acceptance_reference": {"kind": "formal_rest_cursor_v1"}},
           "project": {"name": "method"}, "source": {"seeds": ["{{seed_url_1}}"]}}
    original = yaml.safe_dump(raw).encode()
    method.write_bytes(original)
    mw = QWidget()
    current = CrawlConfig(project_name="dirty")
    mw._config, mw._config_path, mw._project_root = current, tmp_path / "current.yaml", tmp_path
    mw._yaml_editor, mw._config_history, mw._autosave = Mock(), Mock(), Mock()
    mw._bind_application_controllers = Mock()
    manager = ConfigManager(mw)
    prompt = Mock(return_value=True)
    monkeypatch.setattr(manager, "confirm_unsaved_changes", prompt)
    monkeypatch.setattr(QMessageBox, "information", Mock())
    monkeypatch.setattr(QMessageBox, "critical", Mock())
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(method), ""))
    monkeypatch.setattr(QInputDialog, "getItem", lambda *_: ("修订", True))
    assert not manager._open_recent(str(method))
    assert mw._config is current and mw._config_path == tmp_path / "current.yaml"
    prompt.assert_not_called()
    mw._yaml_editor.flush_pending_edit.assert_not_called()
    mw._autosave.reset.assert_not_called()
    assert not manager.save_config_as()
    mw._config_path = method  # A formerly valid task path was replaced on disk.
    assert not manager.save_config()
    mw._config_history.snapshot.assert_not_called()
    mw._bind_application_controllers.assert_not_called()
    assert method.read_bytes() == original
    mw.close()
    app.processEvents()


@pytest.mark.parametrize("callback", [MainWindow._request_run, MainWindow._show_preflight, MainWindow._request_trial_run])
def test_failed_save_never_runs_the_previous_path(tmp_path, callback):
    window = SimpleNamespace(_config_delegate=Mock(), _config_path=tmp_path / "old.yaml",
                             _run_delegate=Mock(), _start_sample_run=Mock())
    window._config_delegate.save_config.return_value = False
    callback(window)
    window._run_delegate.run_task.assert_not_called()
    window._start_sample_run.assert_not_called()
    assert not hasattr(window, "_preflight_pending")
