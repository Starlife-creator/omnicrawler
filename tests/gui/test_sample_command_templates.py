"""A sample-template copy never runs a command or exports task data."""
from __future__ import annotations

import ast
import shlex
from typing import Any
from unittest.mock import Mock

import pytest


@pytest.fixture
def sample_menu(tmp_path, monkeypatch, qapp):
    from PySide6.QtWidgets import QApplication, QMenu, QWidget

    from omnicrawler.gui.core.config_serializer import load_yaml_versioned
    from omnicrawler.gui.delegates.config_manager import ConfigManager
    from omnicrawler.gui.delegates.menu import MenuBuilder
    from omnicrawler.gui.widgets.toast import ToastManager

    path = tmp_path / "PRIVATE path $ENV & (TASK).yaml"
    path.write_text("""
project: {name: PRIVATE, task_id: PRIVATE-ID, workspace: PRIVATE-WORKSPACE}
source: {kind: file, local_files: [PRIVATE-PAGE.json]}
http: {headers: {Authorization: "Bearer PRIVATE-CANARY"}}
ai: {mode: disabled, providers: {test: {api_key: "secret://PRIVATE-REF"}}}
""", encoding="utf-8")
    monkeypatch.setenv("OMNICRAWL_TEMPLATE_SENTINEL", "PRIVATE-ENVIRONMENT")
    model, revision = load_yaml_versioned(path)
    window: Any = QWidget()
    window._config_delegate = ConfigManager(window)
    window._task_canvas = Mock()
    window._task_canvas.get_config.return_value = model
    window._task_canvas.trial_pages.return_value = 4
    window._task_canvas.last_trial = {"preview": [{"text": "PRIVATE-PAGE-CONTENT"}]}
    window._yaml_editor = Mock()
    window._yaml_editor.has_pending_edit.return_value = False
    window._config_delegate.activate_document(model, path, disk_sha256=revision)
    clipboard, toast = Mock(), Mock()
    monkeypatch.setattr(QApplication, "clipboard", lambda: clipboard)
    monkeypatch.setattr(ToastManager, "instance", lambda: toast)

    def forbidden(*args, **kwargs):
        pytest.fail("Copy may not save a draft, access credentials, use a network, or start a job")

    monkeypatch.setattr(window._config_delegate, "save_config", forbidden)
    monkeypatch.setattr("omnicrawler.core.secrets_store.SecretsStore.set", forbidden)
    monkeypatch.setattr("omnicrawler.core.secrets_store.SecretsStore.get", forbidden)
    monkeypatch.setattr("socket.socket.connect", forbidden)
    monkeypatch.setattr("subprocess.Popen", forbidden)
    monkeypatch.setattr("omnicrawler.sdk.sample", forbidden)
    monkeypatch.setattr("omnicrawler.cli.main", forbidden)
    menu = QMenu(window)
    builder = MenuBuilder(window)
    try:
        builder._add_sample_templates(menu)
        submenu = menu.actions()[0].menu()
        assert isinstance(submenu, QMenu)
        actions = submenu.actions()
        assert [action.text() for action in actions] == ["CLI", "Python SDK"]
        submenu.hide()
        clipboard.setText.assert_not_called()
        yield window, path, actions, clipboard, toast
    finally:
        window.close()
        window.deleteLater()
        qapp.processEvents()


def test_copy_only_comments_and_current_sample_limit(sample_menu):
    window, path, (cli, sdk), clipboard, toast = sample_menu
    before = path.read_bytes()
    cli.trigger()
    text = clipboard.setText.call_args.args[0]
    assert text == '# omnicrawler sample --config "<SAVED_YAML>" --pages 4'
    assert shlex.split(text, comments=True) == []
    window._task_canvas.trial_pages.return_value = 1
    sdk.trigger()
    text = clipboard.setText.call_args.args[0]
    assert text == '# from omnicrawler import sdk\n# sdk.sample("<SAVED_YAML>", pages=1)'
    assert not ast.parse(text).body
    assert clipboard.setText.call_count == toast.success.call_count == 2
    assert "PRIVATE" not in str((clipboard.mock_calls, toast.mock_calls))
    assert path.read_bytes() == before and not window._config_delegate.has_unsaved_changes()
    window._yaml_editor.flush_pending_edit.assert_not_called()


@pytest.mark.parametrize("broken", [
    "draft", "editor", "model", "orphan", "changed", "deleted", "other", "plaintext",
    "zero", "over", "bool", "text", "no-baseline", "no-revision", "snapshot-error", "editor-error",
])
def test_copy_rejects_unbound_or_dirty_without_changing_clipboard(sample_menu, broken):
    window, path, actions, clipboard, toast = sample_menu
    if broken == "draft":
        window._config_path = None
    elif broken == "editor":
        window._yaml_editor.has_pending_edit.return_value = True
    elif broken == "model":
        window._config.project_name = "PRIVATE EDIT"
    elif broken == "orphan":
        window._task_canvas.get_config.return_value = None
    elif broken == "changed":
        path.write_bytes(path.read_bytes() + b"\n# changed")
    elif broken == "deleted":
        path.unlink()
    elif broken == "other":
        other = path.with_name("PRIVATE other.yaml")
        other.write_bytes(path.read_bytes())
        window._config_path = other
    elif broken == "no-baseline":
        window._config_delegate._document_baseline = None
    elif broken == "no-revision":
        window._config_delegate._disk_baseline = None
    elif broken == "snapshot-error":
        window._config_delegate._document_snapshot = Mock(side_effect=ValueError("PRIVATE error"))
    elif broken == "editor-error":
        window._yaml_editor.has_pending_edit.side_effect = RuntimeError("PRIVATE error")
    elif broken == "plaintext":
        window._config.ai_mode = "local"
        window._config.ai_provider = "test"
        window._config.ai_api_key_ref = "PRIVATE-UNSAVED"
    else:
        window._task_canvas.trial_pages.return_value = {
            "zero": 0, "over": 11, "bool": True, "text": "2; PRIVATE",
        }[broken]
    for action in actions:
        action.trigger()
    clipboard.setText.assert_not_called()
    assert toast.warning.call_count == 2 and "PRIVATE" not in str(toast.mock_calls)
    window._yaml_editor.flush_pending_edit.assert_not_called()


def test_distinct_tasks_copy_the_same_templates_without_reading_sources(sample_menu, monkeypatch):
    from omnicrawler.gui.core.config_serializer import load_yaml_versioned

    window, path, actions, clipboard, toast = sample_menu
    other = path.with_name("另一份 'PRIVATE' $NAME.yaml")
    other.write_bytes(path.read_bytes().replace(b"PRIVATE", b"OTHER-CANARY"))
    next_model, rev = load_yaml_versioned(other)
    original = type(path).read_bytes
    reads = []

    def watched(file):
        if file.is_relative_to(path.parent):
            assert file == window._config_path, "Only the saved YAML may be checked"
            reads.append(file)
        return original(file)

    monkeypatch.setattr(type(path), "read_bytes", watched)
    for action in actions:
        action.trigger()
    window._task_canvas.get_config.return_value = next_model
    window._task_canvas.last_trial = {"preview": [{"text": "SECOND RESULT"}]}
    window._config_delegate.activate_document(next_model, other, disk_sha256=rev)
    for action in actions:
        action.trigger()
    calls = clipboard.setText.call_args_list
    assert len(calls) == 4 and calls[:2] == calls[2:]
    assert reads == [path, path, other, other]
    assert toast.success.call_count == 4
    assert all(s not in str(calls) for s in ("PRIVATE", "OTHER-CANARY", "SECOND RESULT", rev))


def test_unvalidated_yaml_is_not_flushed_or_copied(sample_menu, monkeypatch):
    from omnicrawler.gui.views.yaml_editor import YamlEditor

    window, path, actions, clipboard, toast = sample_menu
    editor = window._yaml_editor = YamlEditor(window)
    editor.set_config(window._config)
    original = path.read_bytes()
    flush = Mock(side_effect=AssertionError("copy may not resolve pending edits"))
    monkeypatch.setattr(editor, "flush_pending_edit", flush)
    try:
        editor._editor.setPlainText("project: [")
        assert editor._sync_timer.isActive() and editor.has_pending_edit()
        for action in actions:
            action.trigger()
        assert editor.has_pending_edit() and editor._editor.toPlainText() == "project: ["
        assert path.read_bytes() == original and toast.warning.call_count == 2
        clipboard.setText.assert_not_called()
        flush.assert_not_called()
    finally:
        editor._sync_timer.stop()
