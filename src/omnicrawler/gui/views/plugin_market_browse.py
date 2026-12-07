"""MarketView 的「浏览」域 —— 由 plugin_market.py 抽出的 Mixin（P1-3 第四批）。

涵盖目录浏览与详情展示：
- ``_populate_list`` / ``_matches_filters`` / ``_on_selection_changed``：列表填充与筛选
- ``_show_detail`` / ``_on_listing_loaded`` / ``_on_listing_error``：详情面板与清单文本下载
- ``_entry_of`` / ``_update_action_buttons``：条目查找与动作按钮可用性

以 Mixin 形式保留 ``self`` 语义，宿主属性与全部调用点不变。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QListWidgetItem

from ...services.scenario_cards import describe_card
from ..i18n import _
from .market_aggregation import selected_catalog_url
from .market_row import catalog_row, entry_for_row, restore_row, row_key
from .plugin_market_logic import (
    _TYPE_LABELS,
    _badges,
    _compatibility,
    _entry_plugin_types,
    _entry_strings,
    _install_block_reason,
    _installed_version,
    _official,
    _permission_risk,
    _reviewed,
    _technical_details,
    _tombstone_reason,
    _update_available,
    dependency_badge,
    dependency_badge_tooltip,
)
from .plugin_market_workers import _ListingWorker

if TYPE_CHECKING:
    from PySide6.QtWidgets import (
        QComboBox,
        QLabel,
        QLineEdit,
        QListWidget,
        QPushButton,
        QTextEdit,
        QWidget,
    )

    # 类型检查期把宿主视作 QWidget；运行期仍为 object，不改变 MarketView 的 MRO。
    _Base = QWidget
else:
    _Base = object


class MarketBrowseMixin(_Base):
    """浏览域：目录列表、筛选、详情与动作按钮。"""

    # ---- 宿主契约：实例属性 ----
    _state: str
    _catalog: dict[str, Any] | None
    _catalog_url: str
    _dest_root: Path
    _egress: Any
    _enabled_plugin_ids: set[str]
    _selected_id: str | None
    _listing_worker: _ListingWorker | None
    _listing_generation: int
    #: 决策四「打开即检测」的只读结果：{plugin_id: DependencyStatus}。
    #: 由 _DependencyScanWorker 在后台填充，缺依赖时列表行/详情只画徽标，不弹框。
    _dependency_status: dict[str, Any]
    _search_edit: QLineEdit
    _type_filter: QComboBox
    _mode_filter: QComboBox
    _risk_filter: QComboBox
    _list: QListWidget
    _footer: QLabel
    _detail_name: QLabel
    _detail_meta: QLabel
    _detail_tags: QLabel
    _detail_technical: QLabel
    _detail_capabilities: QLabel
    _detail_summary: QLabel
    _detail_listing: QTextEdit
    _install_btn: QPushButton
    _uninstall_btn: QPushButton
    _enable_btn: QPushButton
    _disable_btn: QPushButton
    _verify_btn: QPushButton

    # ---- 宿主契约：方法（由 MarketActionsMixin 提供）----
    if TYPE_CHECKING:
        def _is_installed(self, plugin_id: str) -> bool: ...
        def _installed_ids(self) -> list[str]: ...
    def _populate_list(self) -> None:
        # §8.4 #4（P1 长列表）：整列表重建不得丢用户状态。
        # 进入时记录当前选中插件与滚动位置；重建后若原选中项仍在列表里，
        # 则恢复其选中与滚动位置（筛选后不在了 ⇒ 维持既有行为：回到第 1 行）。
        previous_key = row_key(self._list.currentItem())
        saved_scroll = self._list.verticalScrollBar().value()

        self._list.blockSignals(True)
        self._list.clear()
        plugins = (self._catalog or {}).get("plugins", []) if self._catalog else []
        visible = [entry for entry in plugins if self._matches_filters(entry)]
        for entry in visible:
            pid = entry.get("id", "")
            name = entry.get("name", pid)
            version = entry.get("version", "")
            installed = self._is_installed(pid)
            plugin_types = _entry_plugin_types(entry)
            mode = str(entry.get("execution_mode") or "subprocess")
            _risk_key, risk_label = _permission_risk(entry)
            type_label = "/".join(_TYPE_LABELS.get(item, item) for item in plugin_types) or _("类型未知")
            mode_label = _("隔离") if mode == "subprocess" else _("进程内")
            badge_text = "".join(f"[{badge}] " for badge in _badges(entry, self._catalog or {}))
            dep_status = self._dependency_status.get(pid)
            dep_badge = dependency_badge(dep_status)
            dep_text = f"{dep_badge} " if dep_badge else ""
            label = f"{name}  v{version}" if version else name
            label += f"  ·  {badge_text}{dep_text}{type_label} · {mode_label} · {risk_label}"
            item = catalog_row(label, entry)
            label = item.text()
            enabled = pid in self._enabled_plugin_ids
            if enabled:
                item.setText(_(f"● [已启用] ✓ {label}"))
            elif installed:
                item.setText(_(f"○ [已禁用] ✓ {label}"))
            else:
                item.setText(_(f"— [未安装] {label}"))
            compatibility = _compatibility(entry)[1]
            project_state = (
                _("当前项目已启用")
                if enabled
                else (_("已安装，但在当前项目禁用") if installed else _("尚未安装"))
            )
            dep_tip = dependency_badge_tooltip(dep_status)
            tooltip_lines = [
                item.toolTip(),
                project_state,
                f"{type_label} · {mode_label} · {risk_label} · {compatibility}",
            ]
            # #77：信任信号分级（官方策展 / 社区索引 / 冲突）——不误导用户以为都经官方审核
            trust = str(entry.get("_trust") or "")
            if trust == "official":
                tooltip_lines.append(_("来源：官方策展索引"))
            elif trust == "community":
                tooltip_lines.append(_("来源：社区索引（未经官方审核）"))
            if entry.get("_conflict"):
                tooltip_lines.append(_("⚠ 同名插件在其他索引中来自不同创作者，请核对来源"))
            if dep_tip:
                tooltip_lines.append(dep_tip)
            item.setToolTip("\n".join(tooltip_lines))
            self._list.addItem(item)

        # 离线时补充展示本地已安装但不在目录中的插件
        if self._state == "offline":
            for pid in self._installed_ids():
                if not any(e.get("id") == pid for e in plugins):
                    item = QListWidgetItem(_(f"✓ {pid}  （本地已安装）"))
                    item.setData(Qt.ItemDataRole.UserRole, pid)
                    item.setToolTip(pid)
                    self._list.addItem(item)

        # tombstones（§4.6 永不折叠第 3 条）：已下架的已安装插件不得静默消失。
        for pid in self._installed_ids():
            already_listed = any(
                self._list.item(row).data(Qt.ItemDataRole.UserRole) == pid
                for row in range(self._list.count())
            )
            if already_listed:
                continue
            reason = _tombstone_reason(self._catalog or {}, pid)
            if reason:
                item = QListWidgetItem(_(f"☠ [已下架] {pid} — {reason}"))
                item.setData(Qt.ItemDataRole.UserRole, pid)
                item.setToolTip(reason)
                self._list.addItem(item)

        self._list.blockSignals(False)
        if self._state == "ready":
            self._footer.setText(_(f"显示 {len(visible)} / {len(plugins)} 个已审核插件。"))
        if self._list.count() > 0:
            restored = restore_row(self._list, previous_key)
            self._list.setCurrentRow(restored if restored is not None else 0)
            if restored is not None:
                # 原选中项仍在：恢复滚动位置（doItemsLayout 确保未显示时滚动范围已就绪）
                self._list.doItemsLayout()
                self._list.verticalScrollBar().setValue(saved_scroll)
        else:
            self._show_detail(None)

    def _matches_filters(self, entry: dict[str, Any]) -> bool:
        query = self._search_edit.text().strip().casefold()
        plugin_types = _entry_plugin_types(entry)
        if query:
            searchable = " ".join(
                [
                    str(entry.get("id", "")),
                    str(entry.get("name", "")),
                    str(entry.get("category", "")),
                    str(entry.get("summary", "")),
                    *_entry_strings(entry, "tags"),
                    *plugin_types,
                ]
            ).casefold()
            if query not in searchable:
                return False
        selected_type = str(self._type_filter.currentData() or "")
        if selected_type and selected_type not in plugin_types:
            return False
        selected_mode = str(self._mode_filter.currentData() or "")
        mode = str(entry.get("execution_mode") or "subprocess")
        if selected_mode and selected_mode != mode:
            return False
        selected_risk = str(self._risk_filter.currentData() or "")
        if selected_risk and selected_risk != _permission_risk(entry)[0]:
            return False
        return True

    def _on_selection_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        self._show_detail(current.data(Qt.ItemDataRole.UserRole) if current is not None else None)

    def _show_detail(self, plugin_id: str | None) -> None:
        self._listing_generation += 1
        generation = self._listing_generation
        self._selected_id = plugin_id
        if not plugin_id:
            self._detail_name.setText(_("未选择插件"))
            self._detail_meta.setText("")
            self._detail_tags.setText("")
            self._detail_technical.clear()
            self._detail_capabilities.setText("")
            self._detail_summary.setText("")
            self._detail_listing.setText("")
            self._update_action_buttons()
            return

        entry = self._entry_of(plugin_id)
        installed = self._is_installed(plugin_id)
        name = (entry or {}).get("name", plugin_id)
        version = (entry or {}).get("version", "")
        publisher = (entry or {}).get("publisher", "")
        category = (entry or {}).get("category", "")
        compat = (entry or {}).get("compatible_core", "")
        license_ = (entry or {}).get("license", "")
        tags = _entry_strings(entry or {}, "tags")
        summary = (entry or {}).get("summary", "")
        plugin_types = _entry_plugin_types(entry or {})
        mode = str((entry or {}).get("execution_mode") or "subprocess")
        permissions = list(_entry_strings(entry or {}, "permissions"))
        domains = list(_entry_strings(entry or {}, "domains"))
        risk_label = _permission_risk(entry or {})[1]
        compatibility = _compatibility(entry or {})[1]
        update_hint = ""
        if installed:
            newer = _update_available(entry or {}, _installed_version(self._dest_root / plugin_id))
            if newer:
                # ★ 永不折叠：更新提示是用户可感行为，不得折叠
                update_hint = _("\n⚠ 有可用更新：v{0}").format(newer)

        self._detail_name.setText(name)
        meta_parts = [
            f"v{version}" if version else "",
            publisher,
            category,
            _(f"兼容 {compat}") if compat else "",
            license_,
            _("当前项目已启用") if plugin_id in self._enabled_plugin_ids else _("当前项目未启用"),
        ]
        self._detail_meta.setText(" · ".join(p for p in meta_parts if p))
        self._detail_tags.setText(_("标签: ") + (", ".join(tags) if tags else "—"))
        type_text = ", ".join(_TYPE_LABELS.get(item, item) for item in plugin_types) or _("未知")
        mode_text = _("隔离子进程") if mode == "subprocess" else _("进程内（高风险审批）")
        permission_text = ", ".join(permissions) if permissions else _("无额外权限")
        domain_text = _("；域名：") + ", ".join(domains) if domains else ""
        ui_notice = (
            _("\n⚠ 原生 UI 只能作为受信任本地进程内插件运行。")
            if "ui" in plugin_types
            else ""
        )
        dep_status = self._dependency_status.get(plugin_id)
        dep_notice = (
            _("\n⚠ {0}").format(dependency_badge_tooltip(dep_status))
            if dep_status is not None and dep_status.missing
            else ""
        )
        self._detail_technical.setText(
            chr(10).join(_("{}：{}").format(label, value) for label, value in _technical_details(entry or {}))
        )
        self._detail_capabilities.setText(
            _(
                "运行扩展点：{0}\n执行模式：{1}\n权限：{2}（{3}）{4}\n兼容性：{5}\n审核状态：{6}{7}"
            ).format(
                type_text,
                mode_text,
                permission_text,
                risk_label,
                domain_text,
                compatibility,
                # ★ 永不折叠（§10.5）：审核状态与权限风险必须一眼可见，不得折叠
                (_("官方认证作者 · ") if _official(entry or {}, self._catalog or {}) else "")
                +                 (_("已审核（维护者复签通过）") if _reviewed(entry or {}) else _("未审核（仅创作者签名）")),
                update_hint,
            )
            + ui_notice
            + dep_notice
        )
        self._detail_summary.setTextFormat(Qt.TextFormat.PlainText)
        self._detail_summary.setText(summary + "\n\n" + describe_card(entry or {}))
        self._detail_listing.setText(
            _(
                "（加载功能说明中...）"
                if entry and entry.get("description_file")
                else "（该插件未提供功能说明）"
            )
        )
        self._update_action_buttons(installed=installed)

        # 懒加载 listing.md
        if entry and entry.get("description_file"):
            rel = entry["description_file"]
            try:
                source = selected_catalog_url(self._catalog or {}, entry, self._catalog_url)
            except ValueError:
                self._on_listing_error(generation)
                return
            if source:
                self._listing_worker = _ListingWorker(source, rel, self._egress, parent=self)
                self._listing_worker.succeeded.connect(
                    lambda text, request=generation: self._on_listing_loaded(request, text)
                )
                self._listing_worker.failed.connect(lambda _e, request=generation: self._on_listing_error(request))
                self._listing_worker.finished.connect(self._listing_worker.deleteLater)
                self._listing_worker.start()
            else:
                self._on_listing_error(generation)

    def _on_listing_loaded(self, generation: int, text: str) -> None:
        if getattr(self, "_worker_shutdown_requested", False):
            return
        if generation == self._listing_generation:
            self._detail_listing.setText(text)

    def _on_listing_error(self, generation: int) -> None:
        if getattr(self, "_worker_shutdown_requested", False):
            return
        if generation == self._listing_generation:
            self._detail_listing.setText(_("（功能说明加载失败）"))

    def _entry_of(self, plugin_id: str) -> dict[str, Any] | None:
        if not self._catalog:
            return None
        return entry_for_row(self._catalog.get("plugins", []), self._list.currentItem(), plugin_id)

    def _update_action_buttons(self, installed: bool | None = None) -> None:
        pid = self._selected_id
        if pid is None:
            self._install_btn.setEnabled(False)
            self._uninstall_btn.setEnabled(False)
            self._enable_btn.setEnabled(False)
            self._disable_btn.setEnabled(False)
            self._verify_btn.setEnabled(False)
            return
        if installed is None:
            installed = self._is_installed(pid)
        can_network = self._state == "ready"
        entry = self._entry_of(pid)
        block_reason = _install_block_reason(entry, catalog=self._catalog, plugin_id=pid) if entry else ""
        self._install_btn.setEnabled(bool(entry) and can_network and not block_reason)
        self._install_btn.setText(_("安装所选版本") if installed else _("安装"))
        self._install_btn.setToolTip(block_reason)
        self._uninstall_btn.setEnabled(installed)
        self._enable_btn.setEnabled(installed and not block_reason)
        self._enable_btn.setText(
            _("重新授权") if pid in self._enabled_plugin_ids else _("启用到当前项目")
        )
        self._disable_btn.setEnabled(installed and pid in self._enabled_plugin_ids)
        self._verify_btn.setEnabled(installed)
