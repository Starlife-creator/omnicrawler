"""Crash recovery tracks an edit session without consuming its only durable copy."""

from copy import deepcopy
from types import SimpleNamespace

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QFileDialog, QLabel, QMessageBox, QWidget  # noqa: E402

from omnicrawler.gui.core import config_serializer  # noqa: E402
from omnicrawler.gui.core.autosave import AutosaveManager  # noqa: E402
from omnicrawler.gui.core.config_model import CrawlConfig  # noqa: E402
from omnicrawler.gui.delegates.config_manager import ConfigManager  # noqa: E402
from omnicrawler.gui.main import MainWindow  # noqa: E402
from omnicrawler.gui.views.task_canvas import TaskCanvas  # noqa: E402
from omnicrawler.gui.views.yaml_editor import YamlEditor  # noqa: E402
from omnicrawler.gui.widgets.toast import ToastManager  # noqa: E402


class _EditorWindow(QWidget):
    """Use the real editor slots without booting network or project services."""

    _on_workspace_changed = MainWindow._on_workspace_changed
    _sync_workspace_to_editor = MainWindow._sync_workspace_to_editor
    _on_editor_sync_to_form = MainWindow._on_editor_sync_to_form
    _on_draft_found = MainWindow._on_draft_found
    _refresh_canvas = MainWindow._refresh_canvas

    def __init__(self, project_root):
        super().__init__()
        self._project_root = project_root
        self._config = CrawlConfig()
        self._config_path = None
        self._config_label = QLabel(self)
        self._config_history = SimpleNamespace(snapshot=lambda *args, **kwargs: None)
        self._settings = SimpleNamespace(add_recent_file=lambda *args: None, ui_mode="simple")
        self._theme_manager = SimpleNamespace(apply_ui_mode=lambda *args: None)
        self._autosave = AutosaveManager(project_root, self)
        self._autosave._timer.setInterval(20)
        # The fixture borrows editor slots without constructing the Results page.
        self._result_delivery = SimpleNamespace(workspace_changed=lambda: None)
        self._config_delegate = ConfigManager(self)
        self._config_delegate.refresh_recent_menu = lambda: None
        self._yaml_editor = YamlEditor(self)
        self._task_canvas = TaskCanvas(self._config, self)
        self._task_canvas.load_config(self._config)
        self._yaml_editor.set_config(self._config)
        self._updating_editor = False
        self._updating_workspace = False
        self._workspace_sync_timer = QTimer(self)
        self._workspace_sync_timer.setSingleShot(True)
        self._workspace_sync_timer.setInterval(1)
        self._workspace_sync_timer.timeout.connect(self._sync_workspace_to_editor)
        self._task_canvas.config_changed.connect(self._on_workspace_changed)
        self._task_canvas.save_requested.connect(self._config_delegate.save_config)
        self._yaml_editor.sync_to_form.connect(self._on_editor_sync_to_form)
        self._config_delegate.mark_document_clean()

    def _bind_application_controllers(self):
        pass

    def _install_plugin_ui(self, **kwargs):
        pass


@pytest.fixture
def window(qapp, tmp_path, monkeypatch):
    monkeypatch.setattr(ToastManager, "instance", lambda: SimpleNamespace(success=lambda *args: None))
    widget = _EditorWindow(tmp_path)
    try:
        yield widget
    finally:
        widget._autosave.reset()
        widget.deleteLater()


def _wait_for_draft(window, project_name=None, description=None):
    for _ in range(100):
        # The writer atomically replaces the draft while holding this lock.
        # Observe a completed file instead of racing Windows' transient replace handle.
        with window._autosave._draft_lock:
            drafts = window._autosave.check_for_drafts()
            for draft in drafts:
                config = config_serializer.load_yaml(draft)
                if ((project_name is None or config.project_name == project_name)
                        and (description is None or config.task_description == description)):
                    return draft
        QTest.qWait(20)
    pytest.fail("No crash draft contained the expected document revision")


def _candidate(window):
    path = window._autosave.autosave_dir / ".autosave_legacy.yaml"
    config_serializer.save_yaml(CrawlConfig(project_name="Recovered task"), path)
    return path


def _answers(monkeypatch, *choices):
    replies = iter(choices)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: next(replies))


def test_canvas_edits_schedule_a_crash_draft_without_touching_saved_yaml(window, tmp_path):
    saved = tmp_path / "task.yaml"
    config_serializer.save_yaml(window._config, saved)
    window._config_delegate.activate_document(window._config, saved)
    window._task_canvas._desc_edit.setText("First canvas draft")
    draft = _wait_for_draft(window, description="First canvas draft")

    window._task_canvas._desc_edit.setText("Latest canvas draft")
    assert _wait_for_draft(window, description="Latest canvas draft") == draft
    assert config_serializer.load_yaml(saved).task_description != "Latest canvas draft"


def test_valid_yaml_editor_edits_keep_the_same_recovery_file(window):
    edited = deepcopy(window._config)
    edited.seed_urls = ["https://example.invalid/"]
    edited.project_name = "Edited YAML task"
    window._yaml_editor._editor.selectAll()
    window._yaml_editor._editor.insertPlainText(config_serializer.to_yaml(edited))
    assert window._yaml_editor.flush_pending_edit()
    draft = _wait_for_draft(window, project_name="Edited YAML task")

    # A task identity edit does not change which recovery file the document owns.
    edited.task_id = CrawlConfig().task_id
    edited.project_name = "Edited YAML identity"
    window._yaml_editor._editor.selectAll()
    window._yaml_editor._editor.insertPlainText(config_serializer.to_yaml(edited))
    assert window._yaml_editor.flush_pending_edit()
    assert _wait_for_draft(window, project_name="Edited YAML identity") == draft
    assert window._autosave.check_for_drafts() == [draft]


def test_canceling_a_recovery_preserves_both_drafts_and_current_document(window, monkeypatch):
    window._task_canvas._desc_edit.setText("Current edits")
    current = _wait_for_draft(window, description="Current edits")
    candidate = _candidate(window)
    _answers(monkeypatch, QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.Cancel)
    window._on_draft_found(str(candidate))

    assert window._config.task_description == "Current edits"
    window._task_canvas._desc_edit.setText("More current edits")
    assert _wait_for_draft(window, description="More current edits") == current
    assert config_serializer.load_yaml(candidate).project_name == "Recovered task"


def test_recovery_survives_failed_or_canceled_save_as_and_clears_after_success(
    window, tmp_path, monkeypatch,
):
    candidate = _candidate(window)
    _answers(monkeypatch, QMessageBox.StandardButton.Yes)
    window._on_draft_found(str(candidate))

    assert candidate.exists()
    assert window._config_delegate.has_unsaved_changes()
    assert window._config_path is None
    assert window._config.project_name == "Recovered task"

    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: ("", ""))
    assert not window._config_delegate.save_config()
    assert candidate.exists()

    destination = tmp_path / "formal.yaml"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(destination), ""))
    monkeypatch.setattr(QMessageBox, "critical", lambda *args: None)

    def fail_save(*args):
        raise OSError("synthetic write failure")

    with monkeypatch.context() as failing:
        failing.setattr(config_serializer, "save_yaml", fail_save)
        assert not window._config_delegate.save_config()
    assert candidate.exists()

    assert window._config_delegate.save_config()
    assert not candidate.exists()
    assert config_serializer.load_yaml(destination).project_name == "Recovered task"
    assert not window._config_delegate.has_unsaved_changes()


def test_recovery_discard_only_removes_the_active_draft(window, tmp_path, monkeypatch):
    candidate = _candidate(window)
    other = candidate.with_name(".autosave_other.yaml")
    config_serializer.save_yaml(CrawlConfig(), other)
    _answers(monkeypatch, QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.Discard)
    window._on_draft_found(str(candidate))
    assert candidate.exists()

    # Changing the project folder does not detach an active recovered draft.
    next_autosave = AutosaveManager(tmp_path / "other_project", window)
    window._autosave.transfer_to(next_autosave)
    window._autosave = next_autosave
    window._config_delegate.new_config()

    assert not candidate.exists()
    assert other.exists()
    assert not window._config_delegate.has_unsaved_changes()


@pytest.mark.parametrize("from_file_dialog", [False, True], ids=["recent", "open-dialog"])
def test_reopening_current_file_keeps_edits_saved_during_confirmation(
    window, tmp_path, monkeypatch, from_file_dialog,
):
    task_file = tmp_path / "task.yaml"
    original = CrawlConfig(project_name="Original task", seed_urls=["https://example.invalid/"])
    config_serializer.save_yaml(original, task_file)
    window._config_delegate.activate_document(original, task_file)
    window._refresh_canvas()

    edited = deepcopy(original)
    edited.project_name = "User's edited task"
    window._yaml_editor._editor.selectAll()
    window._yaml_editor._editor.insertPlainText(config_serializer.to_yaml(edited))
    assert window._yaml_editor.flush_pending_edit()
    assert window._config_delegate.has_unsaved_changes()
    assert config_serializer.load_yaml(task_file).project_name == "Original task"

    _answers(monkeypatch, QMessageBox.StandardButton.Save)
    if from_file_dialog:
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(task_file), ""))
        window._config_delegate.open_config()
    else:
        assert window._config_delegate._open_recent(str(task_file))

    assert config_serializer.load_yaml(task_file).project_name == edited.project_name
    assert window._config.project_name == edited.project_name
    assert window._yaml_editor.get_config().project_name == edited.project_name
    assert not window._config_delegate.has_unsaved_changes()

    window._task_canvas._desc_edit.setText("A separate follow-up edit")
    assert window._config_delegate.save_config()
    saved = config_serializer.load_yaml(task_file)
    assert saved.project_name == edited.project_name
    assert saved.task_description == "A separate follow-up edit"


@pytest.fixture
def library_task(window, tmp_path, monkeypatch):
    """Real local YAML discovery, parameter form and editor, with scripted modal choices."""
    from omnicrawler.gui.core.template_loader import TemplateLoader
    from omnicrawler.gui.template_library_dialog import TemplateLibraryDialog
    from omnicrawler.gui.views.template_parameters import TemplateParametersDialog

    user_dir = tmp_path / "templates"
    user_dir.mkdir()
    (user_dir / "library.yaml").write_text(
        "template:\n  id: local/library\n  name: Library lookup\n  placeholders:\n"
        "    limit: {label: Row limit, type: integer, default: 10}\n"
        "project: {name: Author task}\nsource: {kind: rest, seeds: ['https://example.invalid/books']}\n"
        "crawl: {max_pages: '{{limit}}'}\n",
        encoding="utf-8",
    )
    window._template_loader = TemplateLoader(tmp_path / "builtin", user_dir)

    def select(dialog):
        dialog._accept_selected()
        return dialog.result()

    def enter_limit(dialog):
        dialog.inputs["limit"].setText("7")
        dialog._validate()
        return dialog.result()

    monkeypatch.setattr(TemplateLibraryDialog, "exec", select)
    monkeypatch.setattr(TemplateParametersDialog, "exec", enter_limit)

    current = tmp_path / "my-task.yaml"
    original = CrawlConfig(project_name="Original", workspace="work/books",
                           seed_urls=["https://example.invalid/my-books"], max_pages=3)
    config_serializer.save_yaml(original, current)
    window._config_delegate.activate_document(original, current)
    window._config_label.setText(current.name)
    window._refresh_canvas()
    return current


def _type_yaml(window, text):
    window._yaml_editor._editor.selectAll()
    window._yaml_editor._editor.insertPlainText(text)
    assert window._yaml_editor.has_pending_edit()


def test_template_apply_uses_latest_yaml_and_saves_the_same_document(window, library_task, monkeypatch):
    before = library_task.read_bytes()
    window._config.task_description = "Existing crash draft"
    window._config_delegate.schedule_draft()
    active_draft = _wait_for_draft(window, description="Existing crash draft")
    edit = deepcopy(window._config)
    edit.project_name = "Edited before preview"
    _type_yaml(window, config_serializer.to_yaml(edit))
    previews = []

    def apply(box):
        previews.append(box.detailedText())
        return QMessageBox.StandardButton.Apply

    monkeypatch.setattr(QMessageBox, "exec", apply)
    window._config_delegate.show_template_library()

    assert len(previews) == 1 and "crawl.max_pages" in previews[0]
    for model in (window._config, window._yaml_editor.get_config(), window._task_canvas.get_config()):
        assert model.project_name == edit.project_name
        assert model.max_pages == 7 and model.source_kind == "rest"
        assert (model.task_id, model.workspace, model.seed_urls) == (edit.task_id, edit.workspace, edit.seed_urls)
    assert not window._yaml_editor.has_pending_edit()
    assert window._config_path == library_task and window._config_label.text() == library_task.name
    assert window._config_delegate.has_unsaved_changes()
    assert library_task.read_bytes() == before
    assert _wait_for_draft(window, project_name=edit.project_name) == active_draft
    assert config_serializer.load_yaml(active_draft).max_pages == 7

    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: pytest.fail("unexpected Save As"))
    assert window._config_delegate.save_config()
    saved = config_serializer.load_yaml(library_task)
    assert (saved.project_name, saved.max_pages, saved.task_id) == (edit.project_name, 7, edit.task_id)
    assert not active_draft.exists() and not window._config_delegate.has_unsaved_changes()


@pytest.mark.parametrize("action", ["invalid", "cancel", "new-yaml", "new-canvas", "switched-file"])
def test_template_preview_does_not_replace_unapproved_edits(window, library_task, monkeypatch, action):
    before = library_task.read_bytes()
    edit = deepcopy(window._config)
    edit.project_name = "Keep my edits"
    raw = "project: [unfinished" if action == "invalid" else config_serializer.to_yaml(edit)
    if action in {"invalid", "cancel"}:
        _type_yaml(window, raw)
    other = library_task.with_name("other.yaml")
    warnings, previews = [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, message: warnings.append(message))

    def decide(box):
        previews.append(box.detailedText())
        if action == "cancel":
            return QMessageBox.StandardButton.Cancel
        if action == "new-yaml":
            _type_yaml(window, raw)
        elif action == "new-canvas":
            window._task_canvas._desc_edit.setText("Newer canvas edit")
        elif action == "switched-file":
            window._config_delegate.activate_document(deepcopy(window._config), other)
        return QMessageBox.StandardButton.Apply

    monkeypatch.setattr(QMessageBox, "exec", decide)
    window._config_delegate.show_template_library()

    assert len(previews) == (0 if action == "invalid" else 1)
    assert bool(warnings) is (action != "cancel")
    assert window._config_path == (other if action == "switched-file" else library_task)
    assert library_task.read_bytes() == before and not other.exists()
    assert window._config.max_pages == 3 and window._config.source_kind != "rest"
    if action == "new-canvas":
        assert window._config.task_description == "Newer canvas edit"
    if action in {"invalid", "new-yaml"}:
        assert window._yaml_editor.has_pending_edit()
        assert window._yaml_editor._editor.toPlainText() == raw
    if action == "cancel":
        assert window._yaml_editor.flush_pending_edit()
        assert window._config.project_name == edit.project_name


@pytest.mark.parametrize("case", [
    "changed", "english", "embedded", "array", "same", "empty", "cancel", "dual", "other-dual", "port-dual",
])
def test_composition_does_not_discard_an_explicit_entry_edit(window, library_task, tmp_path, monkeypatch, case):
    import json

    import yaml

    from omnicrawler.gui.i18n import get_current_language, set_language
    from omnicrawler.gui.views.template_parameters import TemplateParametersDialog

    old = "https://old.invalid/products.json"
    fresh = "https://new.invalid/products.json"
    seeds = [] if case in {"empty", "cancel"} else [old, "https://old.invalid/more"]
    if case.endswith("dual"):
        seeds = [old]
    original = CrawlConfig(project_name="Original", workspace="work/items", seed_urls=seeds, max_pages=3)
    config_serializer.save_yaml(original, library_task)
    window._config_delegate.activate_document(original, library_task)
    window._refresh_canvas()
    before = library_task.read_bytes()
    entry, spec, text = ["{{products_url}}"], {"required": True}, old if case == "same" else fresh
    if case == "embedded":
        entry, text = ["https://new.invalid/{{products_url}}"], "products.json"
    if case == "array":
        entry, spec, text = "{{products_url}}", {"type": "array", "required": True}, json.dumps([fresh])
    template = {
        "template": {"id": "local/products", "name": "Products", "placeholders": {"products_url": spec}},
        "project": {"name": "Catalog"},
        "source": {"kind": "rest", "seeds": entry},
        "crawl": {"max_pages": 7},
    }
    if case.endswith("dual"):
        template["source"]["params"] = {"entry": "{{products_url}}"}
        if case == "dual":
            text = "https://old.invalid/catalog"
        elif case == "port-dual":
            text = "https://old.invalid:8443/catalog"
    (tmp_path / "templates/library.yaml").write_text(yaml.safe_dump(template), encoding="utf-8")
    previews, warnings = [], []

    def edit(dialog):
        dialog.inputs["products_url"].setText(text)
        dialog._validate()
        return dialog.result()

    def decide(box):
        previews.append(box.text())
        return QMessageBox.StandardButton.Cancel if case == "cancel" else QMessageBox.StandardButton.Apply

    monkeypatch.setattr(TemplateParametersDialog, "exec", edit)
    monkeypatch.setattr(QMessageBox, "warning", lambda _parent, _title, message: warnings.append(message))
    monkeypatch.setattr(QMessageBox, "exec", decide)
    language = get_current_language()
    try:
        set_language("en_US" if case == "english" else "zh_CN")
        window._config_delegate.show_template_library()
    finally:
        set_language(language)

    conflict = case in {"changed", "english", "embedded", "array", "other-dual", "port-dual"}
    assert len(previews) == (0 if conflict else 1)
    assert len(warnings) == int(conflict)
    if case == "dual":
        assert "请求参数" in previews[0] and "原地址" in previews[0] and text not in previews[0]
        assert window._config.passthrough["source"]["params"]["entry"] == text
    if conflict:
        if case == "english":
            assert "entry" in warnings[0] and "new task" in warnings[0]
        else:
            assert "入口" in warnings[0] and "新任务" in warnings[0]
        assert all(part not in warnings[0] for part in ("old.invalid", "new.invalid", "products.json"))
    for model in (window._config, window._yaml_editor.get_config(), window._task_canvas.get_config()):
        assert model.seed_urls == ([fresh] if case == "empty" else seeds)
        assert model.max_pages == (7 if case in {"same", "empty", "dual"} else 3)
        assert model.task_id == original.task_id and model.workspace == original.workspace
    assert library_task.read_bytes() == before
    assert window._config_delegate.has_unsaved_changes() is (case in {"same", "empty", "dual"})


def test_reapplying_unchanged_template_keeps_existing_trial(window, library_task, monkeypatch):
    from omnicrawler.gui.i18n import _

    messages = []
    monkeypatch.setattr(ToastManager, "instance", lambda: SimpleNamespace(success=messages.append, info=messages.append))
    monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.StandardButton.Apply)
    window._config_delegate.show_template_library()
    window._task_canvas.set_trial_result(True, "offline fixture")
    assert window._task_canvas.trial_matches_fields()

    monkeypatch.setattr(QMessageBox, "exec", lambda self: pytest.fail("nothing new to apply"))
    window._config_delegate.show_template_library()
    assert window._config_path == library_task and window._task_canvas.trial_matches_fields()
    assert messages[-1] == _("没有需要修改的配置")


def test_form_saves_only_the_edited_primary_seed(window, tmp_path) -> None:
    """The single URL box owns the first entry, not the whole ordered task scope."""
    import yaml
    from PySide6.QtTest import QSignalSpy

    seeds = [f"https://offline.invalid/{section}" for section in ("news", "books", "events")]
    overrides = {seeds[-1]: "events-template"}
    cfg_path = tmp_path / "sections.yaml"
    cfg_path.write_text(yaml.safe_dump({
        "project": {"name": "sections", "workspace": "ws"},
        "source": {"kind": "static_html", "seeds": seeds, "seed_template_overrides": overrides},
    }), encoding="utf-8")
    assert window._config_delegate._open_recent(str(cfg_path))
    canvas = window._task_canvas
    canvas._desc_edit.setText("Edited description")
    canvas._save_btn.click()
    saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert saved["project"]["description"] == "Edited description"
    assert saved["source"]["seeds"] == seeds
    assert saved["source"]["seed_template_overrides"] == overrides

    yaml_requested = QSignalSpy(canvas.yaml_view_requested)
    assert not canvas._more_seeds_btn.isHidden() and "2" in canvas._more_seeds_btn.text()
    canvas._more_seeds_btn.click()
    assert yaml_requested.count() == 1

    # Clearing and retyping is a sequence of textChanged signals. Neither the
    # interim blank nor another form edit may consume the next entry as primary.
    canvas._url_edit.clear()
    canvas._max_pages.setValue(7)
    canvas._save_btn.click()
    assert yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["source"]["seeds"] == seeds[1:]
    replacement = "https://offline.invalid/arts"
    canvas._url_edit.setText(replacement)
    canvas._save_btn.click()
    saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert saved["source"]["seeds"] == [replacement, *seeds[1:]]
    assert saved["source"]["seed_template_overrides"] == overrides

    canvas._ai_plan_enabled = False
    canvas._start_btn.click()
    canvas._save_btn.click()
    assert yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["source"]["seeds"] == [replacement, *seeds[1:]]


def test_opening_a_seedless_local_task_clears_previous_intent(window, tmp_path) -> None:
    """Opening a local-file task must not inherit the previous site's URL or description."""
    import yaml

    previous = tmp_path / "previous.yaml"
    previous.write_text(
        "project: {name: previous, workspace: previous-ws, description: Previous task}\n"
        "source: {kind: static_html, seeds: [https://previous.invalid/a, https://previous.invalid/b]}\n",
        encoding="utf-8",
    )
    (tmp_path / "input.html").write_text("<p>local only</p>", encoding="utf-8")
    local = tmp_path / "local.yaml"
    local.write_text("project: {name: local, workspace: local-ws}\n"
                     "source: {kind: file, local_files: [input.html]}\n", encoding="utf-8")
    assert window._config_delegate._open_recent(str(previous))
    assert window._config_delegate._open_recent(str(local))
    canvas = window._task_canvas
    canvas._max_pages.setValue(7)
    canvas._save_btn.click()
    saved = yaml.safe_load(local.read_text(encoding="utf-8"))
    assert saved["source"]["seeds"] == []
    assert saved["source"]["local_files"] == ["input.html"]
    assert not saved["project"].get("description")
    assert canvas._url_edit.text() == canvas._desc_edit.text() == ""
    assert not canvas._start_btn.isEnabled() and canvas._more_seeds_btn.isHidden()


def test_simple_mode_shows_yaml_rule_locations_without_project_values(window, monkeypatch):
    from PySide6.QtWidgets import QListWidget, QPushButton

    from omnicrawler.gui.delegates.theme import ThemeManager

    monkeypatch.setattr(ToastManager, "instance", lambda: SimpleNamespace(info=lambda *_: None))
    window._nav = QListWidget(window)
    window._toggle_btn = QPushButton(window)
    window._advanced_summary = QLabel(window)
    manager = window._theme_manager = ThemeManager(window)
    cfg = config_serializer.from_yaml("""
project: {name: local}
source:
  kind: static_html
  seeds: [https://example.invalid/a, https://other.invalid/b]
  pagination: {type: page, parameter: index, start: 1, end: 3}
crawl: {same_host: true, allow_domains: [example.invalid]}
extract:
  fields:
    private_column: {selector: span.private_rule, required: true}
""")
    window._config_delegate.activate_document(cfg, None)
    window._refresh_canvas()
    before = deepcopy(cfg)
    summary = window._advanced_summary
    assert not summary.isHidden()
    assert all(path in summary.text() for path in ("crawl.allow_domains", "source.pagination", "extract.fields"))
    for mode in ("professional", "developer", "simple"):
        manager.apply_ui_mode(mode)
        assert summary.isHidden() == (mode != "simple")
        assert window._config is cfg and cfg == before and not window._config_delegate.has_unsaved_changes()
    assert "private" not in summary.text() and ".invalid" not in summary.text()

    from omnicrawler.gui import i18n

    lang = i18n.get_current_language()
    try:
        i18n.set_language("en_US")
        manager.apply_ui_mode("simple")
        assert "Professional mode" in summary.text() and "Allowed domains (crawl.allow_domains)" in summary.text()
        assert "private" not in summary.text() and ".invalid" not in summary.text()
    finally:
        i18n.set_language(lang)
    assert window._config is cfg and cfg == before and not window._config_delegate.has_unsaved_changes()

    manager.bind_rule_summary()
    from_editor = deepcopy(cfg)
    from_editor.passthrough["crawl"].pop("allow_domains")
    window._yaml_editor.sync_to_form.emit(from_editor)
    assert "crawl.allow_domains" not in summary.text()
    assert "crawl.same_host" in summary.text()
    active = summary.text()
    window._task_canvas._same_host_chk.setChecked(False)
    assert "crawl.same_host" in summary.text() and summary.text() != active
    window._task_canvas._same_host_chk.setChecked(True)
    assert summary.text() == active


def test_simple_summary_marks_declarations_without_disclosing_opaque_names(window, monkeypatch):
    from PySide6.QtWidgets import QListWidget, QPushButton

    from omnicrawler.gui.delegates.theme import ThemeManager

    monkeypatch.setattr(ToastManager, "instance", lambda: SimpleNamespace(info=lambda *_: None))
    window._nav = QListWidget(window)
    window._toggle_btn = QPushButton(window)
    window._advanced_summary = QLabel(window)
    window._theme_manager = ThemeManager(window)
    cfg = config_serializer.from_yaml("""
project: {name: local}
source: {kind: static_html, seeds: [https://example.invalid/]}
egress: {enabled: false, maximum_requests: 7}
plugins: {enabled_market_plugins: [opaque_provider]}
transformers: [{name: opaque_provider, options: {path: opaque_path}}]
outputs: {exporter: opaque_provider}
opaque_section: {key: opaque_value}
""")
    window._config_delegate.activate_document(cfg, None)
    original = deepcopy(cfg)
    window._refresh_canvas()
    text = window._advanced_summary.text()
    assert "outputs.exporter" in text and "transformers" in text
    assert "opaque" not in text and "maximum_requests" not in text and ".invalid" not in text
    assert cfg == original and not window._config_delegate.has_unsaved_changes()

    ordinary = config_serializer.from_yaml("""
project: {name: simple}
source: {kind: static_html, seeds: [https://example.invalid/]}
egress: {enabled: true, maximum_requests: 0}
outputs: {exporter: default, plugin_exporters: []}
""")
    window._config_delegate.activate_document(ordinary, None)
    window._refresh_canvas()
    current = window._advanced_summary.text()
    assert "outputs.exporter" not in current and "maximum_requests" not in current and "plugins" not in current
    assert "transformers" not in current and "opaque" not in current
