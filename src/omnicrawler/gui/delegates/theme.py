"""Theme, accessibility, and display scaling delegate."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

from ..accessibility import AccessibilityProfile, apply_accessibility
from ..design_system import apply_design_system
from ..i18n import _
from ..motion_signal import MotionSignal
from ..navigation import ROW_TO_KEY, NavIndex, NavKey
from ..widgets.toast import ToastManager
from ._base import _BaseDelegate

if TYPE_CHECKING:
    from ..core.config_model import CrawlConfig


def _rule_locations(config: CrawlConfig) -> list[str]:
    """Only fixed YAML locations, never project-controlled keys or values.

    Reading the live controls must not serialize the draft: serialization can
    prune entries or persist provider settings. Omitted keys can survive the
    YAML overlay; distinguish those from an explicit, current control value.
    """
    from ...core.config_defaults import DEFAULTS
    from ...services.ux_service import advanced_rule_summary

    data = config.passthrough

    def section(name: str) -> dict[str, Any]:
        value = data.get(name)
        return value if isinstance(value, dict) else {}

    labels: list[str] = []
    if config.seed_urls or not config.same_host:
        labels.append(_("同站限制开启（crawl.same_host）") if config.same_host else _("同站限制关闭（crawl.same_host）"))
    crawl = section("crawl")
    if crawl.get("allow_domains"):
        labels.append(_("域名范围（crawl.allow_domains）"))
    if crawl.get("allow_patterns") or crawl.get("deny_patterns"):
        labels.append(_("链接筛选（crawl.allow_patterns / deny_patterns）"))
    if config.pagination:
        labels.append(_("分页（source.pagination）"))
    elif section("source").get("pagination") or crawl.get("pagination"):
        labels.append(_("原分页待核对（source.pagination / crawl.pagination）"))

    fields = section("extract").get("fields")
    if any(field.required for field in config.fields):
        labels.append(_("必填列（extract.fields）"))
    elif isinstance(fields, dict) and any(isinstance(f, dict) and f.get("required") for f in fields.values()):
        labels.append(_("原必填列待核对（extract.fields）"))
    if config.topic_include_any or config.topic_include_all or config.topic_exclude:
        labels.append(_("主题筛选（selection.topic）"))

    egress = section("egress")
    if egress.get("enabled", True) is True:
        if egress.get("allowed_domains"):
            labels.append(_("出站域名（egress.allowed_domains）"))
        limit = egress.get("maximum_requests")
        if type(limit) is int and limit > 0:
            labels.append(_("请求上限（egress.maximum_requests）"))

    outputs = section("outputs")
    if outputs.get("exporter") not in (None, "", "default"):
        labels.append(_("指定导出器（outputs.exporter）"))
    if outputs.get("plugin_exporters"):
        labels.append(_("追加导出（outputs.plugin_exporters）"))
    if data.get("transformers"):
        labels.append(_("转换声明（transformers）"))
    if section("plugins"):
        labels.append(_("插件设置（plugins）"))
    if section("auth").get("provider") or section("session").get("persist_cookies"):
        labels.append(_("身份或会话设置（auth / session）"))
    # The form adds the default browser engine on every edit. It isn't a new rule.
    count, _sections = advanced_rule_summary({
        key: value for key, value in data.items()
        if isinstance(key, str) and not (key == "browser" and value == {"engine": DEFAULTS["browser"]["engine"]})
    })
    if count:
        labels.append(_("已保留 {0} 个高级配置段，不代表已启用").format(count))
    return labels


class ThemeManager(_BaseDelegate):
    """Manages themes, accessibility, and display scaling."""

    def bind_rule_summary(self) -> None:
        """Connect after the existing editor slots so a rejected draft is never advertised."""
        self._mw._task_canvas.config_changed.connect(self._refresh_rule_summary)
        self._mw._yaml_editor.sync_to_form.connect(self._refresh_rule_summary)

    def _refresh_rule_summary(self) -> None:
        mw = self._mw
        if not hasattr(mw, "_advanced_summary"):
            return
        bar = mw._advanced_summary
        labels = _rule_locations(mw._config) if mw._settings.ui_mode == "simple" else []
        bar.setTextFormat(Qt.TextFormat.PlainText)
        bar.setText(_("专业模式 → YAML 查看：{0}").format(" · ".join(labels)) if labels else "")
        bar.setVisible(bool(labels))

    def apply_ui_mode(self, mode: str) -> None:
        mw = self._mw
        if mode not in {"simple", "professional", "developer"}:
            mode = "simple"
        mw._settings.ui_mode = mode
        if hasattr(mw, "_help_center"):
            mw._help_center.set_context(mode, {
                "source_kind": mw._config.source_kind,
                "process_pdf": mw._config.process_pdf,
                "monitor_same_url": mw._config.monitor_same_url,
            })
        if not hasattr(mw, "_nav"):
            return
        # 核心工作流在所有模式都可见；技术工具随用户能力渐进披露（按稳定 NavKey 判定，不依赖静态行号）。
        simple_hidden_keys = {
            NavKey.PDF_WORKBENCH,
            NavKey.CONVERT_TOOL,
            NavKey.YAML_EDITOR,
            NavKey.EVIDENCE,
            NavKey.SCENE,
            NavKey.LOGIN_SESSION,
            NavKey.QML_SHOWCASE,
            NavKey.CHANGE_MONITOR,
            NavKey.PLUGIN_MARKET,
            NavKey.DEVELOPER,
        }
        developer_only_keys = {
            NavKey.EVIDENCE,
            NavKey.PLUGIN_MARKET,
            NavKey.DEVELOPER,
        }
        key_by_row = getattr(mw, "_nav_key_by_row", ROW_TO_KEY)
        for index in range(mw._nav.count()):
            item = mw._nav.item(index)
            assert item is not None
            key = key_by_row.get(index)
            if key == NavKey.GROUP_WORK:
                hidden = False
            elif key in (NavKey.GROUP_AUTOMATION, NavKey.GROUP_TOOLS, NavKey.GROUP_ADVANCED):
                hidden = mode == "simple"
            else:
                hidden = key in simple_hidden_keys if mode == "simple" else (
                    key in developer_only_keys if mode == "professional" else False
                )
            item.setHidden(hidden)
        mw._toggle_btn.setVisible(mode != "simple")
        if hasattr(mw, "_schedule_action"):
            mw._schedule_action.setVisible(mode != "simple")
        if hasattr(mw, "_resource_profile_combo"):
            mw._resource_profile_combo.setVisible(mode != "simple")
        if hasattr(mw, "_resource_label"):
            mw._resource_label.setVisible(mode != "simple")
        if hasattr(mw, "_task_canvas"):
            mw._task_canvas.set_simple_mode(mode == "simple")
        self._refresh_rule_summary()
        current_item = mw._nav.currentItem()
        if current_item is not None and current_item.isHidden():
            row_by_key = getattr(mw, "_nav_row_by_key", {})
            mw._nav.setCurrentRow(row_by_key.get(NavKey.WORKSPACE, NavIndex.WORKSPACE))
        messages = {
            "simple": _("简单模式：仅显示创建、试跑、运行和结果等核心操作"),
            "professional": _("专业模式：可编辑 YAML 和高级采集规则"),
            "developer": _("开发者模式：显示完整配置与诊断工具"),
        }
        ToastManager.instance().info(messages[mode])

    def change_resource_profile(self) -> None:
        mw = self._mw
        profile = str(mw._resource_profile_combo.currentData())
        if profile not in {"economy", "balanced", "performance"}:
            return
        mw._config.resource_profile = profile  # type: ignore[assignment]
        resources = mw._config.passthrough.setdefault("resources", {})
        if isinstance(resources, dict):
            resources["profile"] = profile
        descriptions = {
            "economy": _("省电模式：最多 2 个并发、1 个浏览器实例"),
            "balanced": _("均衡模式：笔记本日常推荐"),
            "performance": _("全速模式：建议插电并保持散热"),
        }
        ToastManager.instance().info(descriptions[profile])

    def refresh_accessibility(self) -> None:
        mw = self._mw
        app = QApplication.instance()
        if app is None:
            return
        assert isinstance(app, QApplication)
        apply_accessibility(app, AccessibilityProfile(
            mw._settings.interface_scale,
            mw._settings.high_contrast,
            mw._settings.color_blind_friendly,
            mw._settings.reduced_motion,
        ))
        MotionSignal.instance().notify(mw._settings.reduced_motion)
        self.apply_visual_theme()
        if hasattr(mw, "_page_transition"):
            mw._page_transition.reduced_motion = mw._settings.reduced_motion

    def apply_visual_theme(self) -> None:
        mw = self._mw
        app = QApplication.instance()
        if app is None:
            return
        assert isinstance(app, QApplication)
        theme = mw._settings.theme
        if theme == "system":
            theme = "dark" if app.palette().color(QPalette.ColorRole.Window).lightness() < 128 else "light"
        mw._visual_tokens = apply_design_system(
            app, theme,
            high_contrast=mw._settings.high_contrast,
            color_blind_friendly=mw._settings.color_blind_friendly,
            # 缩放必须传进来：QSS 里的绝对 px 会覆盖 app 字体，
            # 不传给设计系统的话「界面缩放」对 QSS 控件无效（§A-23）。
            scale=mw._settings.interface_scale,
        )
        background = getattr(mw, "_active_plugin_background", None)
        if background is not None and background.active:
            background._apply_host_surface_theme(True)
            minimized = bool(
                mw.windowState() & Qt.WindowState.WindowMinimized
            ) or not mw.isVisible()
            background._set_host_paused(mw._settings.reduced_motion or minimized)

    def set_interface_scale(self, value: int) -> None:
        mw = self._mw
        mw._settings.interface_scale = value
        self.refresh_accessibility()
        mw._set_status(_("界面缩放已应用；部分控件将在重新打开窗口后达到最佳布局"))

    def set_accessibility_option(self, name: str, value: bool) -> None:
        mw = self._mw
        setattr(mw._settings, name, value)
        self.refresh_accessibility()

    def set_theme(self, theme: str) -> None:
        mw = self._mw
        mw._settings.theme = theme
        self.apply_visual_theme()

    def toggle_dnd(self, enabled: bool) -> None:
        mw = self._mw
        mw._dnd_mode = enabled
        mw._settings.dnd_enabled = enabled
        self.update_dnd_label()

    def update_dnd_label(self) -> None:
        mw = self._mw
        if mw._dnd_mode:
            mw._dnd_label.setText("🌙 DND")
            mw._dnd_label.setVisible(True)
        else:
            mw._dnd_label.setText("☀️")
            mw._dnd_label.setVisible(False)
