"""市场索引源管理对话框（#77 Phase 1）。

职责单一：把 `commands/plugins_catalog.py` 的 list/add/remove 变成可点的界面。
**不在这里写任何 YAML**——增删与启用/停用/优先级都走同一条命令层路径（与 CLI 一致），
避免 GUI 与 CLI 各写一套配置逻辑而漂移。

信任信号分级在列表里直接可见（官方策展 / 社区索引未审核），并明示"隐式官方源"。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from ..i18n import _
from ..widgets.toast import ToastManager

_TRUST_LABEL = {
    "official": _("官方策展"),
    "community": _("社区索引（未经官方审核）"),
}


class MarketSourcesDialog(QDialog):
    """列出 / 添加 / 移除 / 启用停用 / 调整优先级。"""

    def __init__(self, config_path: Path | str | None, parent: Any = None) -> None:
        """``config_path=None`` 表示**只改应用级源**（无已保存项目时）。"""
        super().__init__(parent)
        self._config_path = str(config_path) if config_path is not None else None
        self.setWindowTitle(_("管理市场索引源"))
        self.setAccessibleName(_("管理市场索引源"))
        self.resize(720, 420)
        self._setup_ui()
        self.reload()

    # ── UI ────────────────────────────────────────────────
    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        self._status = QLabel(_("正在读取索引配置…"))
        self._status.setAccessibleName(_("索引配置状态"))
        root.addWidget(self._status)

        self._list = QListWidget()
        self._list.setAccessibleName(_("已配置的市场索引列表"))
        root.addWidget(self._list, 1)

        # 添加行：URL + 类型 + 优先级
        add_row = QHBoxLayout()
        self._url_edit = QLineEdit()
        self._url_edit.setPlaceholderText(_("索引 URL（如 https://example.com/my-catalog）"))
        self._url_edit.setAccessibleName(_("新索引 URL"))
        self._kind_box = QComboBox()
        self._kind_box.setAccessibleName(_("新索引类型"))
        for value, label in (
            ("community", _("社区索引")),
            ("topic", _("主题聚合")),
            ("curated", _("官方策展（自建官方源时才选）")),
        ):
            self._kind_box.addItem(label, value)
        self._priority_box = QSpinBox()
        self._priority_box.setRange(0, 9999)
        self._priority_box.setValue(100)
        self._priority_box.setAccessibleName(_("新索引优先级"))
        add_btn = QPushButton(_("添加"))
        add_btn.setAccessibleName(_("添加索引"))
        add_btn.clicked.connect(self._on_add)
        add_row.addWidget(self._url_edit, 1)
        add_row.addWidget(self._kind_box)
        add_row.addWidget(self._priority_box)
        add_row.addWidget(add_btn)
        root.addLayout(add_row)

        action_row = QHBoxLayout()
        for label, slot in (
            (_("启用/停用"), self._on_toggle),
            (_("优先级 ↑"), lambda: self._on_priority(-10)),
            (_("优先级 ↓"), lambda: self._on_priority(10)),
            (_("移除"), self._on_remove),
        ):
            button = QPushButton(label)
            button.setAccessibleName(label)
            button.clicked.connect(slot)
            action_row.addWidget(button)
        action_row.addStretch(1)
        close_btn = QPushButton(_("关闭"))
        close_btn.setAccessibleName(_("关闭"))
        close_btn.clicked.connect(self.accept)
        action_row.addWidget(close_btn)
        root.addLayout(action_row)

        hint = QLabel(
            _(
                "说明：官方策展索引由维护者审核；社区索引未经官方审核，安装仍会校验创作者签名。"
                "优先级小的先展示；停用的索引不参与聚合但配置保留。"
            )
        )
        hint.setWordWrap(True)
        root.addWidget(hint)

        # ★ 2026-11-29：``gui/views/download_channels.py``（四类下载通道的声明化真源）
        # 此前零调用方 —— 而 ``docs/MARKET_ECOSYSTEM.md`` 承诺了「源与下载镜像设置」
        # 统一管理这四条通道。这里的对话框正是用户改源的实际入口，把说明卡接进来：
        # 用户看到的不再只是「索引怎么配」，而是「这四条通道的防篡改能力是否相同」。
        #
        # 用声明式渲染（``describe_channels()``），不在视图里重写通道知识 ——
        # 否则「通道有几条、各带什么哈希」会出现第二份真源。
        from .download_channels import OFFICIAL_VS_MIRROR_NOTES, describe_channels

        channel_box = QComboBox()
        channel_box.setAccessibleName(_("下载通道说明"))
        # ★ 2026-12-01：这个下拉**是说明文字，不是选择器**，但 QComboBox 默认会按
        # 最长条目的完整宽度撑开自己的 minimumSizeHint。实测：
        #
        #     对话框声明 720 宽，实际被撑到 **1000 宽**（combo 单项最小宽度 978）
        #
        # 原因是四条通道的文案很长（例如「OCR / AI 模型下载：不提供内容哈希…」）。
        # 结果：窗口一打开就比声明的宽 280px，小屏上超出屏幕。
        #
        # 修法用 Qt 现成的机制：`AdjustToMinimumContentsLengthWithIcon` + 指定可视
        # 字符数 ⇒ 最小宽度按「N 个字符」算而不是「最长那条的完整宽度」；
        # 完整文案放进 tooltip，信息不丢。
        channel_box.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        channel_box.setMinimumContentsLength(28)
        for channel in describe_channels():
            # ★ 2026-12-01：`has_content_hash` 来自 services.asset_trust（唯一真源）。
            #   为 False 的通道（目前只有「OCR / AI 模型上游」）必须在标题上就看得出来，
            #   不能靠用户去读一长句 integrity 说明才发现"这条其实不校验"。
            mark = "" if channel.get("has_content_hash") in (True, None) else _("〔不校验〕")
            label = f"{mark}{channel['title']}（{channel['integrity']}）"
            channel_box.addItem(label, channel["id"])
            channel_box.setItemData(
                channel_box.count() - 1, label, Qt.ItemDataRole.ToolTipRole
            )
        root.addWidget(channel_box)

        for title, body in OFFICIAL_VS_MIRROR_NOTES:
            note = QLabel(f"{title}：{body}")
            note.setWordWrap(True)
            note.setObjectName("muted")
            root.addWidget(note)

    # ── 行为 ──────────────────────────────────────────────
    def _project_sources(self) -> list[dict[str, Any]]:
        """项目配置里的源（兼容老配置；没有项目配置时为空表）。"""
        if not self._config_path:
            return []
        from ...commands.plugins_catalog import catalogs_list as _catalogs_list

        try:
            payload, _code = _catalogs_list(config_path=self._config_path)
        except (OSError, ValueError):
            return []
        return list(payload.get("sources") or [])

    def _all_sources(self) -> list[dict[str, Any]]:
        """应用级源 + 项目级源（同 URL 以应用级为准）。"""
        from ...services.app_market_sources import load_app_sources, merge_sources

        return merge_sources(load_app_sources(), self._project_sources())

    def reload(self) -> None:
        self._list.clear()
        sources = self._all_sources()
        for source in sources:
            trust = _TRUST_LABEL.get(str(source.get("trust")), str(source.get("trust")))
            state = _("启用") if source.get("enabled") else _("停用")
            label = (
                f"{source.get('url', '')}　[{source.get('kind', '')} · {trust}]　"
                f"{_('优先级')}={source.get('priority', '')}　{state}"
            )
            if source.get("implicit"):
                label += _("　（隐式官方源）")
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, str(source.get("url", "")))
            item.setToolTip(
                _("来源：{0}").format(trust)
                + ("\n" + _("该来源来自 catalog_url 的兼容路径，未显式配置。")
                   if source.get("implicit") else "")
            )
            self._list.addItem(item)
        count = len(sources)
        scope = _("应用级（对所有项目生效）")
        self._status.setText(
            _("共 {0} 个索引 · {1}").format(count, scope)
            + "\n"
            + _("来源：应用级设置 + 当前项目配置（同 URL 以应用级为准）。")
        )

    def _current_url(self) -> str:
        item = self._list.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole)) if item is not None else ""

    def _notify(self, payload: dict[str, Any], code: int) -> None:
        message = str(payload.get("detail", ""))
        if payload.get("status") == "ok":
            ToastManager.instance().success(message)
        else:
            ToastManager.instance().warning(message)
        self.reload()

    def _persist(self, sources: list[dict[str, Any]]) -> None:
        """写应用级源。失败要**可见**：静默失败等于用户以为改好了。"""
        from ...services.app_market_sources import save_app_sources

        try:
            save_app_sources(sources)
        except OSError as exc:
            ToastManager.instance().error(_("写入市场源失败: {0}").format(exc))
            return
        self.reload()

    def _on_add(self) -> None:
        url = self._url_edit.text().strip()
        if not url:
            ToastManager.instance().info(_("请先填写索引 URL"))
            return
        kind = str(self._kind_box.currentData())
        priority = int(self._priority_box.value())
        sources = self._all_sources()
        for source in sources:
            if source["url"] == url:
                source.update({"kind": kind, "priority": priority, "enabled": True})
                break
        else:
            sources.append(
                {"url": url, "trust": "", "kind": kind, "priority": priority, "enabled": True}
            )
        ToastManager.instance().success(_("已添加索引 {0}").format(url))
        self._url_edit.clear()
        self._persist(sources)

    def _on_remove(self) -> None:
        url = self._current_url()
        if not url:
            ToastManager.instance().info(_("请先选择一个索引"))
            return
        remaining = [s for s in self._all_sources() if s["url"] != url]
        ToastManager.instance().success(_("已移除索引 {0}").format(url))
        self._persist(remaining)

    def _on_toggle(self) -> None:
        url = self._current_url()
        if not url:
            ToastManager.instance().info(_("请先选择一个索引"))
            return
        sources = self._all_sources()
        current = next((s for s in sources if s["url"] == url), None)
        if current is None:
            ToastManager.instance().warning(_("该索引已不在配置中"))
            self.reload()
            return
        current["enabled"] = not bool(current.get("enabled"))
        self._persist(sources)

    def _on_priority(self, delta: int) -> None:
        url = self._current_url()
        if not url:
            ToastManager.instance().info(_("请先选择一个索引"))
            return
        sources = self._all_sources()
        current = next((s for s in sources if s["url"] == url), None)
        if current is None:
            ToastManager.instance().warning(_("该索引已不在配置中"))
            self.reload()
            return
        current["priority"] = max(0, int(current.get("priority") or 100) + delta)
        self._persist(sources)
