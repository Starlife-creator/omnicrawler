"""Interactive regressions with only local, synthetic task documents."""
from __future__ import annotations

import csv
import json
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QMessageBox, QWidget

from omnicrawler.gui.core.config_model import CrawlConfig
from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml
from omnicrawler.gui.core.csv_page_index import index_csv_pages
from omnicrawler.gui.delegates.config_manager import ConfigManager
from omnicrawler.gui.views.result_table import ResultTable
from omnicrawler.gui.views.yaml_editor import YamlEditor


def _task(name):
    return CrawlConfig(project_name=name, seed_urls=["https://example.invalid/"])


def test_csv_whitespace_selected_export_before_and_after_paging(qapp, tmp_path, monkeypatch):
    from omnicrawler.gui.views import result_table
    monkeypatch.setattr(result_table, "ROWS_PER_PAGE", 1)
    values = ["  leading and trailing  ", "  first\n second  "]
    source = tmp_path / "results.csv"
    with source.open("w", newline="", encoding="utf-8-sig") as stream:
        csv.writer(stream).writerows([["id", " memo "], *[[str(i), value] for i, value in enumerate(values)]])
    early = []
    index_csv_pages(source, rows_per_page=1, on_first_page=lambda headers, rows: early.extend(rows))
    assert early == [["0", values[0]]]
    view = ResultTable()
    assert view._model.load_file(source)
    for page, value in enumerate(values):
        view._model.go_to_page(page)
        view._table.selectRow(0)
        output = tmp_path / f"p{page}.csv"
        assert view.export_selected_rows_csv(output) == 1
        with output.open(encoding="utf-8-sig", newline="") as fh:
            assert list(csv.reader(fh)) == [["id", " memo "], [str(page), value]]
    view.close()


def test_external_editor_tracks_only_current_document_and_scratch(qapp, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr(QDesktopServices, "openUrl", lambda url: opened.append(Path(url.toLocalFile())) or True)
    window = QWidget()
    window._yaml_editor = YamlEditor()
    manager = ConfigManager(window)
    for name in ("first", "second"):
        config = _task(name)
        path = tmp_path / (name + ".yaml")
        path.write_text(to_yaml(config), encoding="utf-8")
        manager.activate_document(config, path)
        window._yaml_editor._open_external()
        assert opened[-1] == path
    first, second = opened
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    edited = _task("changed-by-editor")
    second.write_text(to_yaml(edited), encoding="utf-8")
    window._yaml_editor._check_external_change()
    assert window._yaml_editor.get_config().project_name == "changed-by-editor"
    assert from_yaml(first.read_text(encoding="utf-8")).project_name == "first"
    for name in ("unsaved1", "unsaved2"):
        manager.activate_document(_task(name), None)
        window._yaml_editor._open_external()
        assert from_yaml(opened[-1].read_text(encoding="utf-8")).project_name == name
    assert opened[-1] != opened[-2]
    window.close()


def test_yaml_diff_keeps_selector_and_old_value_after_debounce(qapp, monkeypatch):
    from omnicrawler.gui.views import yaml_editor

    editor = YamlEditor()
    original = from_yaml(to_yaml(_task("diff")))
    source = original.passthrough
    source["extract"]["fields"] = {"headline": {"selector": "h1"}}
    import yaml
    source = json.loads(json.dumps(source))
    original = from_yaml(yaml.safe_dump(source))
    editor.set_config(original)
    editor._editor.setPlainText(editor._editor.toPlainText().replace("selector: h1", "selector: h2"))
    assert editor.flush_pending_edit()
    captured = []

    class Capture:
        def __init__(self, rows, parent):
            captured.extend(rows)

        def exec(self):
            return 0

    monkeypatch.setattr(yaml_editor, "DiffDialog", Capture)
    editor._show_diff()
    selector, = [r for r in captured if r[0].endswith("/selector")]
    assert selector[1:] == ('"h2"', '"h1"')
    editor._apply_choices({selector[0]: "form"})
    assert editor.get_config().passthrough["extract"]["fields"]["headline"]["selector"] == "h1"


def test_zip_export_flushes_current_or_refuses_invalid_text(qapp, tmp_path, monkeypatch):
    from omnicrawler.gui.delegates import config_manager as cm
    window = QWidget()
    window._yaml_editor = YamlEditor()
    manager = ConfigManager(window)
    manager.activate_document(_task("before"), None)
    window._yaml_editor.sync_to_form.connect(lambda config: setattr(window, "_config", config))
    target = tmp_path / "handoff.zip"
    def choose_while_another_document_is_activated(*args):
        # A queued window event can change the model in a modal file picker.
        window._config = _task("different-window-state")
        return str(target), "ZIP"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose_while_another_document_is_activated)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    monkeypatch.setattr(cm.ToastManager, "instance", lambda: type("Toast", (), {"success": lambda *a: None})())
    editor = window._yaml_editor._editor
    editor.setPlainText(editor.toPlainText().replace("name: before", "name: after"))
    manager.export_config_package()
    with zipfile.ZipFile(target) as archive:
        assert from_yaml(archive.read("config.yaml").decode()).project_name == "after"
        assert json.loads(archive.read("manifest.json"))["config_name"] == "after"
    good = target.read_bytes()
    editor.setPlainText("bad: [")
    manager.export_config_package()
    assert target.read_bytes() == good
    window.close()


def test_external_legacy_comments_and_task_identity_survive_editor_roundtrip(qapp, tmp_path):
    from omnicrawler.gui.core.config_serializer import load_yaml

    path = tmp_path / "legacy.yaml"
    # Remove generated identity header and project.task_id, as in legacy task files.
    body = "\n".join(line for line in to_yaml(_task("legacy"), include_generated_header=False).splitlines()
                     if "task_id:" not in line) + "\n# operator note\n"
    path.write_text(body, encoding="utf-8")
    editor = YamlEditor()
    assert editor.load_file(path)
    known_id = load_yaml(path).task_id
    text = editor._editor.toPlainText().replace("name: legacy", "name: changed")
    editor._editor.setPlainText(text)
    assert editor.flush_pending_edit()
    model = editor.get_config()
    assert model.task_id == known_id
    editor.update_from_config(model)
    assert editor._editor.toPlainText() == text
    assert "# operator note" in text
