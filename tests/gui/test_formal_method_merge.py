"""Formal cursor methods need a fresh, strictly rebound task, never a GUI merge."""
from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtWidgets import QApplication, QMessageBox, QWidget

from omnicrawler.gui.core.config_model import CrawlConfig
from omnicrawler.gui.core.config_serializer import save_yaml
from omnicrawler.gui.core.template_loader import TemplateLoader
from omnicrawler.gui.delegates.config_manager import ConfigManager
from omnicrawler.gui.settings import AppSettings
from omnicrawler.gui.template_library_dialog import TemplateLibraryDialog
from omnicrawler.gui.views.template_parameters import TemplateParametersDialog
from omnicrawler.gui.widgets.toast import ToastManager


@pytest.mark.parametrize("entry", ["library", "inspection"])
@pytest.mark.parametrize("case", ["formal", "formal_without_placeholders", "trial"])
def test_gui_merge_requires_a_separate_task_for_formal_methods(tmp_path, monkeypatch, entry, case):
    app = QApplication.instance() or QApplication([])
    templates = tmp_path / "templates"
    templates.mkdir()
    reference: dict[str, object] = {"historical_reference_only": True}
    if case != "trial":
        reference["kind"] = "formal_rest_cursor_v1"
    parameters = {} if case == "formal_without_placeholders" else {"seed_url_1": {"type": "string", "required": True}}
    document = {
        "project": {"name": "Method"},
        "template": {"id": "local/method", "name": "Local", "placeholders": parameters,
                     "acceptance_reference": reference},
        "source": {"kind": "rest", "seeds": ["{{seed_url_1}}" if parameters else "https://example.invalid/new"]},
        "crawl": {"max_pages": 7},
    }
    if case == "trial":
        parameters["site_url"] = {"type": "string", "required": True}
        document["source"]["params"] = {"origin": "{{site_url}}", "entry": "{{seed_url_1}}"}
    (templates / "method.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    window = QWidget()
    window._project_root = tmp_path
    window._template_loader = TemplateLoader(tmp_path / "builtin", templates)
    window._close_after_background_jobs = False
    window._yaml_editor = Mock()
    window._yaml_editor.has_pending_edit.return_value = False
    window._refresh_canvas = Mock()
    window._config_label = Mock()
    origin = "https://example.invalid:8443"
    inspected = origin + "/catalog/search"
    policy = {"allowed_domains": ["example.invalid"], "allowed_ports": [8443], "allowed_schemes": ["https"]}
    original = CrawlConfig(project_name="Current", workspace="work/current", max_pages=3,
                           seed_urls=[origin + "/old"], passthrough={"egress": policy})
    window._config = original
    task = tmp_path / "current.yaml"
    window._config_path = task
    save_yaml(original, task)
    before = task.read_bytes()
    manager = ConfigManager(window)
    notices = []
    prompts = []

    def select(dialog):
        dialog._accept_selected()
        return dialog.result()

    def fill(dialog):
        prompts.append("parameters")
        dialog.inputs["seed_url_1"].setText(inspected)
        dialog.accept()
        return dialog.result()

    def notice(_parent, _title, message):
        notices.append(message)
        return QMessageBox.StandardButton.Ok

    monkeypatch.setattr(AppSettings, "instance", lambda: SimpleNamespace(favorite_templates=[]))
    monkeypatch.setattr(ToastManager, "instance", lambda: Mock())
    monkeypatch.setattr(TemplateLibraryDialog, "exec", select)
    monkeypatch.setattr(TemplateParametersDialog, "exec", fill)
    monkeypatch.setattr(QMessageBox, "warning", notice)
    monkeypatch.setattr(QMessageBox, "information", notice)
    monkeypatch.setattr(QMessageBox, "question", lambda *_: prompts.append("ask") or QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "exec", lambda *_: prompts.append("apply") or QMessageBox.StandardButton.Apply)
    try:
        if entry == "library":
            manager.show_template_library()
        else:
            manager.on_site_inspected(({"recommendations": [{"id": "local/method"}]}, inspected))

        assert task.read_bytes() == before and not (tmp_path / "work").exists()
        if case == "trial":
            assert not notices
            assert prompts == (["parameters", "apply"] if entry == "library" else ["ask", "apply"])
            assert window._config.max_pages == 7 and window._config.seed_urls == original.seed_urls
            assert window._config.passthrough["egress"] == policy
            if entry == "inspection":
                assert window._config.passthrough["source"]["params"] == {"origin": origin, "entry": inspected}
            window._refresh_canvas.assert_called_once()
        else:
            assert not prompts and len(notices) == 1
            assert "omnicrawler templates render" in notices[0] and "run --require-sample-match" in notices[0]
            assert window._config is original and window._config_path == task and original.max_pages == 3
            window._yaml_editor.flush_pending_edit.assert_not_called()
            window._yaml_editor.set_config.assert_not_called()
            window._refresh_canvas.assert_not_called()
    finally:
        window.close()
        app.processEvents()
