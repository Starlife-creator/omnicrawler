"""Configuration new/open/save/import/export and history management."""
from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import yaml
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QVBoxLayout,
)

from ..._version import __version__ as APP_VERSION  # noqa: N812
from ...templates.evidence import formal_reference
from ...templates.recipe_engine import compose_recipe, diff_config
from ...templates.template_catalog import PLACEHOLDER_RE, bundled_template_catalog
from ..core.config_serializer import from_yaml, load_yaml_versioned, to_yaml, verify_yaml_version
from ..core.validator import check_task_destination
from ..core.workers import SiteInspectionWorker
from ..i18n import _
from ..template_library_dialog import TemplateLibraryDialog
from ..widgets.toast import ToastManager
from ._base import _BaseDelegate

if TYPE_CHECKING:
    from ...services.browser_kernels import KernelOption
    from ...templates.template_catalog import TemplateRecord
    from ..core.config_model import CrawlConfig


def _safe_int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _would_discard_seed_edit(record: TemplateRecord, recipe: dict[str, Any],
                             current: list[str], edited: set[str]) -> bool:
    """Composition keeps existing seeds. Never silently discard an edited binding."""
    source = record.config.get("source")
    if not current or not edited or not isinstance(source, dict):
        return False
    original = source.get("seeds")
    target = recipe["source"].get("seeds")
    if isinstance(original, str):
        # A whole-list parameter represents the complete ordered scope.
        return not edited.isdisjoint(PLACEHOLDER_RE.findall(original)) and target != current
    if isinstance(original, list):
        for index, entry in enumerate(original):
            if isinstance(entry, str) and not edited.isdisjoint(PLACEHOLDER_RE.findall(entry)):
                if index >= len(current) or current[index] != target[index]:
                    return True
    return False


def _keeps_same_origin_parameter(record: TemplateRecord, recipe: dict[str, Any], current: list[str]) -> bool:
    """An exact dual binding may retain the value as a request parameter, not a new seed."""
    from ...core.browser_capture import capture_origin

    source = record.config["source"]
    entries, params = source["seeds"], source.get("params")
    if len(current) != 1 or not isinstance(entries, list) or len(entries) != 1 or not isinstance(params, dict):
        return False
    entry = entries[0]
    if not isinstance(entry, str) or not PLACEHOLDER_RE.fullmatch(entry) or entry not in params.values():
        return False
    origin = capture_origin(current[0])
    return origin is not None and capture_origin(recipe["source"]["seeds"][0]) == origin


def _formal_merge_notice(record: TemplateRecord) -> str:
    # render() strips metadata. Trial templates also say historical_reference_only.
    if not formal_reference(record.config):
        return ""
    return _(
        "正式交付生成的方法不能合并到当前任务。请用 omnicrawler templates render "
        "重新绑定原接口、授权域名和参数，另存为新任务。确认访问授权后先用 sample 试跑，"
        "再用 run --require-sample-match 运行。"
    )


class ConfigManager(_BaseDelegate):
    """Configuration new/open/save/import/export and history management."""

    _document_baseline: tuple[str, str] | None = None
    _disk_baseline: tuple[Path, str] | None = None

    @staticmethod
    def _document_snapshot(config: CrawlConfig) -> tuple[str, str]:
        # Generated timestamps are display metadata, not document edits.
        return config.task_id, to_yaml(config, include_generated_header=False)

    def mark_document_clean(self) -> None:
        self._document_baseline = self._document_snapshot(self._mw._config)

    def _model_has_unsaved_changes(self) -> bool:
        if self._document_baseline is None:
            return True
        try:
            return self._document_snapshot(self._mw._config) != self._document_baseline
        except (TypeError, ValueError):
            # A model that cannot be serialized is not a clean document. Let
            # the explicit save or worker report the underlying error.
            return True

    def has_unsaved_changes(self) -> bool:
        mw = self._mw
        editor = getattr(mw, "_yaml_editor", None)
        return bool(
            editor is not None and editor.has_pending_edit()
            or self._model_has_unsaved_changes()
        )

    def _flush_editor(self, *, title: str | None = None) -> bool:
        mw = self._mw
        editor = getattr(mw, "_yaml_editor", None)
        if editor is not None and not editor.flush_pending_edit():
            QMessageBox.warning(mw, title or _("无法保存"), _("请先修正 YAML 编辑器中的错误。"))
            return False
        return True

    def _clear_draft(self) -> None:
        autosave = getattr(self._mw, "_autosave", None)
        if autosave is not None and autosave.has_pending_draft:
            autosave.delete_draft()

    def schedule_draft(self) -> None:
        mw = self._mw
        autosave = getattr(mw, "_autosave", None)
        if autosave is not None:
            if self._model_has_unsaved_changes():
                autosave.set_config(mw._config)
            else:
                self._clear_draft()

    def restore_draft(self, draft_path: str) -> None:
        mw = self._mw
        buttons = QMessageBox.StandardButton
        if QMessageBox.question(
            mw, _("恢复草稿"),
            _("检测到未保存的配置，是否恢复？\n\n草稿文件: {0}").format(draft_path),
            buttons.Yes | buttons.No,
        ) != buttons.Yes:
            return
        path = Path(draft_path)
        config = mw._autosave.load_draft(path)
        if config is None:
            ToastManager.instance().warning(
                _("草稿恢复失败：文件可能已被删除或内容损坏。\n草稿位置：{0}").format(draft_path)
            )
            return
        if not self.confirm_unsaved_changes():
            return
        self.activate_document(config, None, clean=False, recovered_path=path)
        mw._config_label.setText(_("已恢复的草稿"))
        mw._refresh_canvas()
        mw._install_plugin_ui(notify=True)
        ToastManager.instance().success(_("草稿已恢复"))

    def confirm_unsaved_changes(self) -> bool:
        if not self.has_unsaved_changes():
            self._clear_draft()
            return True
        buttons = QMessageBox.StandardButton
        choice = QMessageBox.question(
            self._mw, _("未保存的任务修改"), _("是否保存当前任务的修改？"),
            buttons.Save | buttons.Discard | buttons.Cancel, buttons.Cancel,
        )
        if choice == buttons.Save:
            return self.save_config()
        if choice == buttons.Discard:
            self._clear_draft()
            return True
        return False

    def activate_document(
        self, config: CrawlConfig, path: Path | None, *, clean: bool = True,
        recovered_path: Path | None = None, disk_sha256: str | None = None,
    ) -> None:
        mw = self._mw
        autosave = getattr(mw, "_autosave", None)
        if autosave is not None:
            autosave.reset()
        mw._config = config
        mw._config_path = path
        editor = getattr(mw, "_yaml_editor", None)
        if editor is not None:
            editor.set_config(config)
            editor.bind_document_path(path)
        self._document_baseline = self._document_snapshot(config) if clean else None
        self._disk_baseline = None
        if clean and path is not None and path.is_file():
            if disk_sha256 is None:
                decoded, disk_sha256 = load_yaml_versioned(path)
                if self._document_snapshot(decoded) != self._document_baseline:
                    disk_sha256 = None  # The model does not describe the currently available bytes.
            if disk_sha256 is not None:
                self._disk_baseline = path.resolve(), disk_sha256
        if autosave is not None and not clean:
            autosave.set_config(config, recovered_path=recovered_path)

    def new_config(self) -> None:
        mw = self._mw
        if not self.confirm_unsaved_changes():
            return
        from ..core.config_model import CrawlConfig
        self.activate_document(CrawlConfig(passthrough={"outputs": {"privacy": {}}}), None)
        mw._config_label.setText(_("未保存"))
        mw._refresh_canvas()
        mw._install_plugin_ui(notify=True)

    def open_config(self) -> None:
        mw = self._mw
        filepath, _filter = QFileDialog.getOpenFileName(
            mw, _("打开 YAML 配置"),
            str(mw._project_root / "configs"),
            _("YAML 文件 (*.yaml *.yml);;所有文件 (*)"))
        if filepath:
            self._open_recent(filepath)

    def _open_recent(self, filepath: str) -> bool:
        mw = self._mw
        try:
            path = Path(filepath)
            config, disk_sha256 = load_yaml_versioned(path)
            if formal_reference(config.passthrough):
                QMessageBox.information(mw, _("请另存为新任务"), _(
                    "这是正式方法，不是可编辑任务。请用 omnicrawler templates render 重新绑定原接口、授权域名和参数。"
                ))
                return False
            if not self.confirm_unsaved_changes():
                return False
            # Saving in the prompt can replace the file we just prevalidated.
            current_path = mw._config_path
            if current_path is not None:
                try:
                    reopening = path.samefile(current_path)
                except OSError:
                    reopening = path == current_path
                if reopening:
                    config, disk_sha256 = load_yaml_versioned(path)
                    if formal_reference(config.passthrough):
                        raise ValueError(_("所选文件已变为正式方法，未打开"))
            self.activate_document(config, path, disk_sha256=disk_sha256)
            mw._bind_application_controllers()
            mw._config_label.setText(path.name)
            mw._settings.add_recent_file(filepath)
            self.refresh_recent_menu()
            mw._refresh_canvas()
            mw._install_plugin_ui(notify=True)
            ToastManager.instance().success(_("配置已加载"))
            return True
        except Exception as e:
            QMessageBox.critical(mw, _("加载失败"), str(e))
            return False

    def select_browser_kernel(self, option: KernelOption) -> None:
        """Apply to the current document, never write the market's runtime snapshot."""
        from ...services.browser_kernels import selected_browser_settings

        mw = self._mw
        can_save = mw._config_path is not None and not self.has_unsaved_changes()
        if not self._flush_editor():
            return
        current = mw._config.passthrough.get("browser", {})
        try:
            if not isinstance(current, dict):
                raise ValueError(_("browser 配置必须是对象"))
            updated = selected_browser_settings(current, option)
        except ValueError as exc:
            ToastManager.instance().warning(str(exc))
            return
        mw._config.passthrough["browser"] = updated
        editor = getattr(mw, "_yaml_editor", None)
        if editor is not None:
            editor.set_config(mw._config)
        if can_save and self.save_config():
            return
        # Never save unrelated user edits as a side effect of switching drivers.
        self.schedule_draft()
        ToastManager.instance().info(_("浏览器已在当前项目中切换，保存项目后持久化"))

    def saved_version_for(self, path: Path) -> str:
        version = self._disk_baseline
        if version is None or version[0] != path.resolve():
            raise ValueError(_("无法核对原任务版本，请重新打开核对，或另存当前草稿。"))
        return version[1]

    def copy_sample_template(self, *, sdk: bool) -> None:
        """Copy commented syntax, not a runnable command or an authorization to run."""
        mw = self._mw
        try:
            path = mw._config_path
            config = mw._config
            pages = mw._task_canvas.trial_pages()
            if (
                path is None or self._document_baseline is None
                or mw._task_canvas.get_config() is not config
                or type(pages) is not int or not 1 <= pages <= 10
                or mw._yaml_editor.has_pending_edit()
                # Snapshotting a plaintext key can seal it. Copy must never do that.
                or (config.ai_api_key_ref and not config.ai_api_key_ref.startswith("secret://"))
                or self._document_snapshot(copy.deepcopy(config)) != self._document_baseline
            ):
                raise ValueError
            verify_yaml_version(path, self.saved_version_for(path))
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError, yaml.YAMLError):
            ToastManager.instance().warning(_("请先保存并核对当前任务，再复制试跑模板。"))
            return

        # The validated integer is the only data that can cross the clipboard boundary.
        text = (
            f'# from omnicrawler import sdk\n# sdk.sample("<SAVED_YAML>", pages={pages})'
            if sdk else f'# omnicrawler sample --config "<SAVED_YAML>" --pages {pages}'
        )
        QApplication.clipboard().setText(text)
        ToastManager.instance().success(_("已复制注释模板，未运行。请按终端或 Python 语法转义原任务路径，替换 <SAVED_YAML> 后再移除行首的 #。"))

    def persist_dependency_patch(self, patch: dict) -> bool:
        """Keep the patch in the draft if the version on disk changed."""
        if not patch:
            return True
        self._mw._config.passthrough.update(patch)
        self.schedule_draft()
        return self.save_config() if self._mw._config_path else True

    def save_config(self) -> bool:
        mw = self._mw
        from ..core.config_serializer import save_yaml
        path = mw._config_path
        if path is None:
            return self.save_config_as()
        if not self._flush_editor():
            return False
        try:
            check_task_destination(mw._config, path)
            version = self.saved_version_for(path)
            verify_yaml_version(path, version)
            mw._config_history.snapshot(path, reason="before_save")
            saved_sha256 = save_yaml(mw._config, path, expected_sha256=version)
            self._disk_baseline = path.resolve(), saved_sha256
            if editor := getattr(mw, "_yaml_editor", None):
                editor.set_config(mw._config)
                editor.bind_document_path(path)
            self.mark_document_clean()
            self._clear_draft()
            mw._bind_application_controllers()
            mw._settings.add_recent_file(str(path))
            ToastManager.instance().success(_("已保存"))
            return True
        except Exception as e:
            QMessageBox.critical(mw, _("保存失败"), str(e))
            return False

    def save_config_as(self) -> bool:
        mw = self._mw
        from ..core.config_serializer import save_yaml
        if not self._flush_editor():
            return False
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        default_name = f"{mw._config.project_name}_{timestamp}.yaml"
        filepath, _filter = QFileDialog.getSaveFileName(
            mw, _("另存为 YAML 配置"),
            str(mw._project_root / "configs" / default_name),
            _("YAML 文件 (*.yaml *.yml)"))
        if not filepath:
            return False
        destination = Path(filepath)
        if mw._config_path is not None and destination.resolve() == mw._config_path.resolve():
            return self.save_config()
        candidate = copy.deepcopy(mw._config)
        if mw._config_path and destination.resolve() != mw._config_path.resolve():
            revision = _("同一任务修订（保留身份）")
            independent = _("独立任务副本（新身份与工作区）")
            choice, accepted = QInputDialog.getItem(
                mw, _("另存为任务"), _("选择修订或独立副本；独立副本不会继承监控基线。"),
                [revision, independent], 0, False,
            )
            if not accepted:
                return False
            if choice == independent:
                candidate.task_id = str(uuid4())
                project = candidate.passthrough.get("project")
                if isinstance(project, dict):
                    project.pop("identity_origin", None)
                candidate.created_at = datetime.now().isoformat()
                candidate.workspace = str(destination.parent / "work" / f"{destination.stem}_{candidate.task_id[:8]}")
        try:
            check_task_destination(candidate, destination)
            mw._config_history.snapshot(destination, reason="before_save_as")
            saved_sha256 = save_yaml(candidate, destination)
            self._clear_draft()
            self.activate_document(candidate, destination, disk_sha256=saved_sha256)
            mw._bind_application_controllers()
            mw._config_label.setText(destination.name)
            mw._settings.add_recent_file(filepath)
            self.refresh_recent_menu()
            ToastManager.instance().success(_("配置已保存"))
            return True
        except Exception as e:
            QMessageBox.critical(mw, _("保存失败"), str(e))
            return False

    def refresh_recent_menu(self) -> None:
        mw = self._mw
        mw._recent_menu.clear()
        for filepath in mw._settings.recent_files:
            action = QAction(Path(filepath).name, mw)
            action.setToolTip(filepath)
            action.triggered.connect(lambda checked, p=filepath: self._open_recent(p))
            mw._recent_menu.addAction(action)
        if mw._settings.recent_files:
            mw._recent_menu.addSeparator()
            clear_action = QAction(_("清除最近文件"), mw)
            clear_action.triggered.connect(self.clear_recent)
            mw._recent_menu.addAction(clear_action)

    def clear_recent(self) -> None:
        mw = self._mw
        # A21：走公开接口，不再访问 _settings 私有成员
        mw._settings.clear_recent()
        self.refresh_recent_menu()

    def export_config_package(self) -> None:
        mw = self._mw
        import zipfile

        from ...services.atomic_output import atomic_output
        if not self._flush_editor(title=_("无法导出")):
            return
        # A modal picker runs the Qt event loop. Keep one validated document for both ZIP members.
        snapshot = copy.deepcopy(mw._config)
        filepath, _filter = QFileDialog.getSaveFileName(
            mw, _("导出配置包"), f"{snapshot.project_name}.zip", _("ZIP 文件 (*.zip)"))
        if not filepath:
            return
        try:
            from ...security.security_audit import scan_config_text
            from ..core.config_serializer import to_yaml
            yaml_str = to_yaml(snapshot)
            report = scan_config_text(yaml_str)
            if not report["ok"]:
                lines = "、".join(str(item["line"]) for item in report["findings"])
                raise ValueError(
                    _("导出配置包含明文凭据（第 {} 行），已拒绝导出；请改用 secret:// 引用或环境变量。")
                    .format(lines)
                )
            with atomic_output(Path(filepath), {}) as staged, zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("config.yaml", yaml_str)
                manifest = {"exported_at": datetime.now().isoformat(), "gui_version": APP_VERSION,
                            "config_name": snapshot.project_name, "task_id": snapshot.task_id}
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            ToastManager.instance().success(_("配置包已导出"))
        except Exception as e:
            QMessageBox.critical(mw, _("导出失败"), str(e))

    def import_config_package(self) -> None:
        mw = self._mw
        filepath, _filter = QFileDialog.getOpenFileName(
            mw, _("导入配置包"),
            str(mw._project_root),
            _("ZIP 文件 (*.zip);;所有文件 (*)"))
        if not filepath:
            return
        self._import_from_path(Path(filepath), confirm=True)

    def _import_from_path(self, path: Path, *, confirm: bool = False) -> None:
        mw = self._mw
        import zipfile

        from ..core.config_serializer import from_yaml
        try:
            with zipfile.ZipFile(path, "r") as zf:
                if "config.yaml" not in zf.namelist():
                    raise ValueError(_("无效的配置包：缺少 config.yaml"))
                yaml_str = zf.read("config.yaml").decode("utf-8")
                config = from_yaml(yaml_str)
                if confirm and not self.has_unsaved_changes():
                    reply = QMessageBox.question(
                        mw, _("导入配置"),
                        _("即将导入配置 '{0}'，当前配置将被覆盖，是否继续？").format(config.project_name),
                        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
                    if reply != QMessageBox.StandardButton.Yes:
                        return
                if not self.confirm_unsaved_changes():
                    return
                self.activate_document(config, None, clean=False)
                mw._config_label.setText(_("已导入: ") + config.project_name)
                mw._refresh_canvas()
                ToastManager.instance().success(_("配置包已导入: {0}").format(path.name))
        except Exception as e:
            QMessageBox.critical(mw, _("导入失败"), str(e))

    def show_config_history(self) -> None:
        mw = self._mw
        from ..core.config_serializer import load_yaml
        path = mw._config_path
        if path is None:
            QMessageBox.information(mw, _("配置历史"), _("请先保存当前配置。"))
            return
        versions = mw._config_history.list(path.stem)
        if not versions:
            QMessageBox.information(mw, _("配置历史"), _("保存第二个版本后即可在这里恢复。"))
            return
        dialog = QDialog(mw)
        dialog.setWindowTitle(_("配置历史与恢复"))
        dialog.resize(720, 420)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(_("恢复前会自动备份当前配置。选择一个历史版本：")))
        listing = QListWidget(dialog)
        for version in versions:
            item = QListWidgetItem(f"{version.get('created_at', '')}  {version.get('reason', '')}  {version.get('sha256', '')[:10]}")
            item.setData(Qt.ItemDataRole.UserRole, version["path"])
            listing.addItem(item)
        layout.addWidget(listing)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        _ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        assert _ok_btn is not None
        _ok_btn.setText(_("恢复所选版本"))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        _current = listing.currentItem()
        if _current is None:
            return
        # S3.1.26：恢复前先校验——坏配置不覆盖当前文件
        from ..core.validator import plugin_source_kinds, validate_full_config

        version_path = Path(str(_current.data(Qt.ItemDataRole.UserRole)))
        try:
            candidate = load_yaml(version_path)
            check_task_destination(candidate, path)
            errors, _warnings = validate_full_config(
                candidate,
                extra_source_kinds=plugin_source_kinds(mw._project_root),
            )
        except Exception as exc:
            QMessageBox.critical(
                mw, _("恢复失败"),
                _(f"该历史版本解析失败，未覆盖当前文件：{exc}"),
            )
            return
        if errors:
            QMessageBox.critical(
                mw, _("恢复失败"),
                _("该历史版本配置无效，未覆盖当前文件：\n") + "\n".join(errors),
            )
            return
        # 先备份再恢复；`restore` 自己会拒绝「覆盖前没有对应备份」的情况
        # （判据在 services/config_history.py，可脱 GUI 测试）。
        if not self.confirm_unsaved_changes():
            return
        mw._config_history.snapshot(path, reason="before_restore")
        try:
            mw._config_history.restore(version_path, path)
        except ValueError as exc:
            QMessageBox.critical(mw, _("恢复失败"), str(exc))
            return
        self.activate_document(load_yaml(path), path)
        mw._install_plugin_ui(notify=True)
        mw._refresh_canvas()
        ToastManager.instance().success(_("历史配置已恢复；如需撤销，可再次打开配置历史"))

    def _new_builtin_method(self, catalog: Any, record: TemplateRecord) -> None:
        from ...services.template_receiver import builtin_method, normalize_method_inputs, render_task
        from ..views.template_parameters import TemplateParametersDialog

        mw = self._mw
        if (mw._task_canvas.is_locked() or mw._task_runner.is_running
                or not self._flush_editor(title=_("无法新建方法任务"))):
            return
        if QMessageBox.question(
            mw, _("新建方法任务"),
            _("此操作会新建独立草稿，不会组合或覆盖当前任务。"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes or not self.confirm_unsaved_changes():
            return
        base, base_path = mw._config, mw._config_path
        reviewed = copy.deepcopy(base)
        generation = mw._task_canvas.trial_input_generation
        method = builtin_method(record)
        if method is None:
            raise ValueError(_("所选内置方法已变更，请重新选择。"))
        parameters = TemplateParametersDialog(
            record.metadata.placeholders, {}, mw,
            validate=lambda values: normalize_method_inputs(record, method, values),
        )
        if parameters.exec() != QDialog.DialogCode.Accepted:
            return
        if (mw._config is not base or base != reviewed or mw._config_path != base_path
                or mw._task_canvas.trial_input_generation != generation
                or mw._task_canvas.is_locked() or mw._task_runner.is_running
                or mw._yaml_editor.has_pending_edit()):
            raise ValueError(_("任务已更改，请重新打开模板库"))
        rendered = render_task(catalog, record, parameters.values(), Path.cwd())
        draft = from_yaml(yaml.safe_dump(rendered, allow_unicode=True, sort_keys=False))
        # The template's example path must not reopen any previous output or sample.
        draft.task_id = str(uuid4())
        draft.workspace = f"work/{draft.project_name}_{draft.task_id[:8]}"
        self.activate_document(draft, None, clean=False)
        mw._run_delegate.invalidate_method_trial()
        mw._config_label.setText(_("方法草稿：{0}").format(record.metadata.name))
        mw._refresh_canvas()
        mw._result_delivery.workspace_changed()
        ToastManager.instance().info(_("请独立确认采集入口，保存草稿并重新试跑。"))

    def edit_builtin_method_parameters(self) -> None:
        from ...services.template_receiver import (
            bound_method_parameters,
            normalize_method_edits,
            update_builtin_method,
        )
        from ..views.template_parameters import TemplateParametersDialog

        mw = self._mw
        if (mw._task_canvas.is_locked() or mw._task_runner.is_running
                or not self._flush_editor(title=_("无法编辑方法参数"))):
            return
        base, base_path = mw._config, mw._config_path
        generation = mw._task_canvas.trial_input_generation
        try:
            # Preview cannot seal a plaintext key or prune the live task's fields.
            if base.ai_api_key_ref and not base.ai_api_key_ref.startswith("secret://"):
                raise ValueError(_("请先在任务配置中核对并保存 AI 设置。"))
            snapshot = self._document_snapshot(copy.deepcopy(base))
            current = yaml.safe_load(snapshot[1]) or {}
            bound = bound_method_parameters(current)
            if bound is None:
                raise ValueError(_("当前任务未绑定到可核对的内置方法，请从模板库重新选择。"))
            method, initial = bound
            dialog = TemplateParametersDialog(
                method.declarations, initial, mw, validate=lambda values: normalize_method_edits(method, values),
            )
            if dialog.exec() != QDialog.DialogCode.Accepted:
                return
            selected = dialog.values()
            if selected == initial:
                return
            if (mw._config is not base or mw._config_path != base_path
                    or mw._task_canvas.trial_input_generation != generation
                    or mw._task_canvas.is_locked() or mw._task_runner.is_running
                    or mw._yaml_editor.has_pending_edit()
                    or self._document_snapshot(copy.deepcopy(base)) != snapshot):
                raise ValueError(_("任务已更改，请重新打开方法参数。"))
            candidate = update_builtin_method(current, selected)
            document = from_yaml(yaml.safe_dump(candidate, allow_unicode=True, sort_keys=False))
        except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
            QMessageBox.warning(mw, _("无法编辑方法参数"), str(exc))
            return

        # A new object and generation defeat A → B → A and stale trial callbacks.
        # Keep the path, history and disk baseline; the normal Save owns persistence.
        mw._config = document
        mw._yaml_editor.set_config(document)
        mw._run_delegate.invalidate_method_trial()
        mw._refresh_canvas()
        ToastManager.instance().info(_("参数已改；请保存并重新试跑。"))

    def show_template_library(self) -> None:
        mw = self._mw
        templates = mw._template_loader.discover_templates(force=True)
        if not templates:
            ToastManager.instance().info(_("未找到任何模板"))
            return
        dialog = TemplateLibraryDialog(templates, mw)
        if dialog.exec() != QDialog.DialogCode.Accepted or not dialog.selected_template:
            return
        template = dialog.selected_template
        try:
            from ...services.template_receiver import builtin_method
            from ...templates.template_application import apply_template
            from ...templates.template_catalog import TemplateCatalog
            from ..views.template_parameters import TemplateParametersDialog

            catalog = TemplateCatalog(template.filepath.parent)
            record = next((item for item in catalog.discover() if item.path == template.filepath.resolve()), None)
            if record is None:
                raise ValueError(_("所选模板记录不可用"))
            if template.formal_method_digest or formal_reference(record.config):
                reference = formal_reference(record.config)
                if reference and template.formal_method_digest == "invalid" and not reference.get("method_sha256"):
                    QMessageBox.information(mw, _("另存为新任务"), _formal_merge_notice(record))
                    return
                if not reference or reference.get("method_sha256") != template.formal_method_digest:
                    raise ValueError(_("所选方法已变更，请重新打开模板库核对"))
                self._save_formal_receiver(catalog, record)
                return
            if builtin_method(record) is not None:
                self._new_builtin_method(catalog, record)
                return
            if not self._flush_editor(title=_("未应用模板")):
                return
            # Parameter and preview dialogs run nested event loops. Bind the edit to
            # the reviewed document and revision, not whichever model is open later.
            base_path = mw._config_path
            revision = self._document_snapshot(mw._config)
            current = yaml.safe_load(revision[1]) or {}
            recipe = dict(record.config)
            entry_note = ""
            if record.metadata.placeholders:
                initial: dict[str, Any] = {}
                seeds = current.get("source", {}).get("seeds", [])
                if seeds:
                    for name in record.metadata.placeholders:
                        if name.casefold() == "site_url":
                            initial[name] = seeds[0]
                parameters = TemplateParametersDialog(record.metadata.placeholders, initial, mw)
                if parameters.exec() != QDialog.DialogCode.Accepted:
                    return
                recipe = catalog.render(record, parameters.values(), strict=True)
                if _would_discard_seed_edit(record, recipe, seeds, parameters.edited_names):
                    if not _keeps_same_origin_parameter(record, recipe, seeds):
                        QMessageBox.warning(mw, _("未应用模板"), _(
                            "组合模板会保留原入口，无法应用你填写的新入口。请在新任务中使用该模板，并重新确认访问权限。"
                        ))
                        return
                    entry_note = _("你填写的地址只用作请求参数，采集入口仍是当前任务的原地址。要更换入口，请使用新任务。")
            application = apply_template(current, recipe, preserve_choices=True)
            if not application.changes:
                ToastManager.instance().info(entry_note or _("没有需要修改的配置"))
                return
            candidate = from_yaml(yaml.safe_dump(application.after, allow_unicode=True, sort_keys=False))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(mw, _("模板不可用"), str(exc))
            return
        preview = "\n".join(
            f"{item.get('business_section', item['path'])}: "
            f"{item.get('business_change', item['change_type'])} — {item['path']}"
            for item in application.changes[:18]
        )
        box = QMessageBox(mw)
        box.setWindowTitle(_("组合模板"))
        box.setAccessibleName(_("组合模板确认"))
        summary = _("将模板能力组合到当前任务，不覆盖名称、入口网址、主题、已有字段和输出选择。")
        box.setText(f"{summary}\n{entry_note}" if entry_note else summary)
        box.setInformativeText(template.why or template.description)
        box.setDetailedText(preview)
        box.setStandardButtons(QMessageBox.StandardButton.Apply | QMessageBox.StandardButton.Cancel)
        if box.exec() != QMessageBox.StandardButton.Apply:
            return
        try:
            still_current = (
                mw._config_path == base_path and not mw._yaml_editor.has_pending_edit()
                and self._document_snapshot(mw._config) == revision
            )
        except (TypeError, ValueError):
            still_current = False
        if not still_current:
            QMessageBox.warning(mw, _("未应用模板"), _("任务已更改，请重新打开模板库查看最新预览。"))
            return
        # Composition is an edit to this document, not Save As or a new task.
        # Keep the current file, clean baseline and recovery session until Save.
        mw._config = candidate
        mw._yaml_editor.set_config(candidate)
        if base_path is None:
            mw._config_label.setText(_("组合模板: ") + template.display_name)
        mw._refresh_canvas()
        if mw._config.has_placeholders():
            QMessageBox.warning(
                mw,
                _("存在占位符"),
                _("模板包含尚未替换的占位符（{{...}}），直接运行可能采集不到数据，请先在编辑器中替换。"),
            )
        else:
            ToastManager.instance().success(_("模板能力已组合；建议先试跑 3 页"))

    def _save_formal_receiver(self, catalog: Any, record: TemplateRecord) -> None:
        """Save independently. Open only after a separate choice using the ordinary unsaved-edits guard."""
        from ...services.template_receiver import prepare_receiver, receiver_inputs, save_receiver
        from ..views.template_parameters import TemplateParametersDialog

        mw = self._mw
        parameters = TemplateParametersDialog(receiver_inputs(record), {}, mw)
        if parameters.exec() != QDialog.DialogCode.Accepted:
            return
        target, _filter = QFileDialog.getSaveFileName(
            mw, _("另存为新任务"), str(mw._project_root / "configs" / "new-cursor-task.yaml"),
            _("YAML 文件 (*.yaml *.yml)"), options=QFileDialog.Option.DontConfirmOverwrite,
        )
        if not target:
            return
        destination = Path(target)
        if not destination.suffix:
            destination = destination.with_suffix(".yaml")
        workspace = Path(mw._config.workspace).expanduser()
        if not workspace.is_absolute():
            workspace = mw._project_root / workspace
        draft = prepare_receiver(catalog, record, parameters.values(), destination, current_workspace=workspace)
        approval = QMessageBox(mw)
        approval.setWindowTitle(_("确认新任务的访问范围"))
        approval.setTextFormat(Qt.TextFormat.PlainText)
        approval.setText(_("只保存新的独立任务，不会发送请求。确认此任务可访问以下接口？"))
        approval.setInformativeText(f"{draft.endpoint}\n" + _("采集页数上限：%s") % draft.max_pages)
        approval.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        approval.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if approval.exec() != QMessageBox.StandardButton.Yes:
            return
        active_path = mw._config_path
        active_workspace = (mw._project_root / Path(mw._config.workspace).expanduser()).resolve()
        if ((active_path is not None and draft.destination == active_path.resolve())
                or draft.destination.is_relative_to(active_workspace) or draft.workspace.is_relative_to(active_workspace)):
            raise ValueError(_("当前任务已变更，请重新选择目标位置"))
        saved = save_receiver(draft, access_confirmed=True)
        if QMessageBox.question(mw, _("已另存为新任务"), _("现在打开新任务？"),
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            self._open_recent(str(saved))

    def inspect_site(self, url: str) -> None:
        mw = self._mw
        mw._statusbar.showMessage(_("正在安全探测网址并识别模板…"))
        worker = SiteInspectionWorker(
            url,
            mw._config.task_intent,
            robots_fail_closed=bool(
                (mw._config.passthrough.get("http") or {}).get("robots_fail_closed", True)
            ),
            parent=mw,
        )
        worker.succeeded.connect(self.on_site_inspected)
        worker.failed.connect(self.on_site_inspection_failed)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(lambda: self._finish_inspection_job(worker))
        mw._inspection_jobs.append(worker)
        worker.start()

    def _finish_inspection_job(self, worker: SiteInspectionWorker) -> None:
        mw = self._mw
        mw._inspection_jobs = [job for job in mw._inspection_jobs if job is not worker]
        mw._finish_deferred_close_if_safe()

    def on_site_inspection_failed(self, message: str) -> None:
        mw = self._mw
        if mw._close_after_background_jobs:
            return
        ToastManager.instance().error(_("智能识别失败"))
        QMessageBox.warning(
            mw,
            _("智能识别失败"),
            _("无法安全完成探测。原配置没有改变。\n\n") + message,
        )

    def on_site_inspected(self, payload: tuple[Any, ...]) -> None:
        mw = self._mw
        if mw._close_after_background_jobs:
            return
        report, url = payload
        recommendations = list(report.get("recommendations", []))
        lines = [
            _("页面类型: ") + str(report.get("page_type", "unknown")),
            _("动态页面: ") + (_("是") if report.get("dynamic") else _("否")),
            _("CMS: ") + (", ".join(report.get("cms", [])) or _("未识别")),
            _("分页: ") + (", ".join(report.get("pagination", [])) or _("未识别")),
            "",
            _("推荐模板:"),
        ]
        catalog = bundled_template_catalog([mw._project_root / "templates"])
        for index, item in enumerate(recommendations[:5], 1):
            record = catalog.get(str(item.get("id", "")))
            name = record.metadata.name if record else str(item.get("id"))
            reasons = "、".join(str(value) for value in item.get("reasons", []))
            lines.append(_(f"  {index}. {name} — {reasons or '安全通用回退'}"))
        if not recommendations:
            QMessageBox.information(mw, _("智能识别结果"), "\n".join(lines))
            return
        best_id = str(recommendations[0].get("id", ""))
        record = catalog.get(best_id)
        if record is not None and (notice := _formal_merge_notice(record)):
            QMessageBox.information(mw, _("智能识别结果"), "\n".join(lines) + "\n\n" + notice)
            return
        reply = QMessageBox.question(
            mw,
            _("智能识别结果"),
            "\n".join(lines) + "\n\n" + _("是否套用第一项模板？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if record is None:
            QMessageBox.warning(mw, _("模板不可用"), best_id)
            return
        # PySide 6.11 rejects UrlFormattingOption in adjusted(); remove only the path.
        site = QUrl(url)
        site.setPath("")
        origin = site.toString().rstrip("/")
        values: dict[str, str] = {}
        for key in record.metadata.placeholders:
            lowered = key.casefold()
            if lowered == "site_url":
                values[key] = origin
            elif "url" in lowered:
                values[key] = url
        rendered = catalog.render(record, values, strict=False)
        current = yaml.safe_load(to_yaml(mw._config)) or {}
        composed = compose_recipe(current, rendered)
        changes = diff_config(current, composed)
        preview = [f"{change.path}: {change.before!r} → {change.after!r}" for change in changes[:18]]
        if len(changes) > 18:
            preview.append(_(f"…另有 {len(changes) - 18} 项"))
        confirm = QMessageBox(mw)
        confirm.setWindowTitle(_("组合建议预览"))
        confirm.setAccessibleName(_("组合建议预览"))
        confirm.setText(_("模板只会补充所需能力；任务名称、入口网址、主题、已有字段和输出选择将保留。"))
        confirm.setInformativeText(
            (record.metadata.why or record.metadata.description)
            + (_(f"\n限制：{record.metadata.limitations}") if record.metadata.limitations else "")
        )
        confirm.setDetailedText("\n".join(preview) or _("没有需要修改的配置"))
        confirm.setStandardButtons(QMessageBox.StandardButton.Apply | QMessageBox.StandardButton.Cancel)
        if confirm.exec() != QMessageBox.StandardButton.Apply:
            return
        mw._config = from_yaml(yaml.safe_dump(composed, allow_unicode=True, sort_keys=False))
        mw._config_path = None
        mw._config_label.setText(_("智能模板: ") + record.metadata.name)
        mw._refresh_canvas()
        ToastManager.instance().info(_("智能模板已加载；请检查红色占位符后运行"))

    def open_ai_service_center(self) -> None:
        from ..views.ai_service_center import AIServiceCenterDialog

        mw = self._mw
        ai_config = self._load_ai_config_from_env()
        dialog = AIServiceCenterDialog(ai_config, mw, workspace=mw._project_root)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._save_ai_config_to_env(ai_config)

    def _load_ai_config_from_env(self) -> dict[str, Any]:
        from ...core.ai_env import load_ai_config_sidecar, load_ai_env

        mw = self._mw
        env_vars = load_ai_env(mw._project_root)
        config: dict[str, Any] = {"mode": "disabled"}
        provider = env_vars.get("OMNICRAWL_AI_PROVIDER", "disabled")
        if provider != "disabled":
            config["mode"] = "enabled"
            config["default_provider"] = "default"
            config.setdefault("providers", {})["default"] = {
                "type": provider,
                "base_url": env_vars.get("OMNICRAWL_AI_BASE_URL", ""),
                "model": env_vars.get("OMNICRAWL_AI_MODEL", ""),
                "api_key": env_vars.get("OMNICRAWL_AI_API_KEY", ""),
                "timeout_seconds": _safe_int(env_vars.get("OMNICRAWL_AI_TIMEOUT"), 60),
            }
        sidecar = load_ai_config_sidecar(mw._project_root)
        if sidecar:
            sidecar_providers = sidecar.get("providers", {})
            if isinstance(sidecar_providers, dict) and "default" in sidecar_providers:
                sidecar_providers["default"].pop("api_key", None)
            for key, value in sidecar.items():
                if key != "api_key":
                    config[key] = value
        return config

    def _save_ai_config_to_env(self, config: dict[str, Any]) -> None:
        from ...core.ai_env import save_ai_config_sidecar, save_ai_env, sync_ai_env_to_os
        from ...core.credentials import seal_secret

        mw = self._mw
        updates: dict[str, str | None] = {}
        if config.get("mode") == "disabled":
            updates["OMNICRAWL_AI_PROVIDER"] = "disabled"
            updates["OMNICRAWL_AI_BASE_URL"] = None
            updates["OMNICRAWL_AI_MODEL"] = None
            updates["OMNICRAWL_AI_API_KEY"] = None
            updates["OMNICRAWL_AI_TIMEOUT"] = None
        else:
            provider = config.get("providers", {}).get("default", {})
            api_key = str(provider.get("api_key", "")).strip()
            try:
                if api_key:
                    api_key = seal_secret("ai.env.OMNICRAWL_AI_API_KEY", api_key)
            except Exception:  # noqa: BLE001
                QMessageBox.warning(
                    mw,
                    _("无法安全保存"),
                    _(
                        "API key 无法加密存储（secrets_store 不可用），已拒绝写入明文，请检查系统凭据库或设置 {var}。"
                    ).format(var="OMNICRAWL_MASTER_PASSWORD"),
                )
                return
            updates["OMNICRAWL_AI_PROVIDER"] = provider.get("type", "openai_compatible")
            updates["OMNICRAWL_AI_BASE_URL"] = provider.get("base_url", "")
            updates["OMNICRAWL_AI_MODEL"] = provider.get("model", "")
            updates["OMNICRAWL_AI_API_KEY"] = api_key
            updates["OMNICRAWL_AI_TIMEOUT"] = str(provider.get("timeout_seconds", 60))
        save_ai_env(updates, project_root=mw._project_root)
        sync_ai_env_to_os(updates)
        save_ai_config_sidecar(mw._project_root, config)
