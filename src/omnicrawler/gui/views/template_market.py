"""模板市场面板 — 市场分发模板（对齐 Helios 三层体系：插件/模板/分块共享信任链）。

模板是声明式配置（YAML），经 ed25519 验签后安装到 ``templates_installed/<id>/``，
由 ``TemplateCatalog`` 的用户目录自动发现。签名/信任模型与 OmniCrawler 市场一致：
维护者签名自动信任，创作者签名走信任列表（P2P 提示），未签名拒绝。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ...plugins.market_client import (
    catalog_cache_path,
    download_template_and_verify,
    fetch_catalog_verified,
    fetch_resource,
    verify_market_installation,
)
from ...plugins.market_eligibility import catalog_compatibility
from ...services.scenario_cards import describe_card
from ..core.background_worker import BackgroundWorker
from ..core.worker_owned_widget import WorkerOwnedWidget
from ..design_system import FONT_FAMILY_MONO, RADIUS, ThemeManager, scaled_font_px
from ..i18n import _
from ..widgets.empty_state import EmptyState, sync_list_empty_state
from ..widgets.status_indicator import StatusIndicator
from ..widgets.toast import ToastManager
from .market_aggregation import selected_catalog_url
from .market_row import catalog_row, entry_for_row, restore_row, row_key


def _market_egress(project_root: Path) -> Any:
    """Lazily build a shared EgressBroker for curated template-market traffic.

    B08-002 家族：与 plugin_market 对齐——模板目录下载/安装同样必须跨
    EgressBroker 的策略/预算/审计边界，而不是裸 urlopen。默认 broker 安全，
    因 egress 默认仅限制私网目标并计数请求。
    """
    from ...core.config import DEFAULTS, AppConfig, deep_merge
    from ...security.egress import EgressBroker

    raw = deep_merge(dict(DEFAULTS), {"egress": {"audit": True}})
    raw.setdefault("project", {"name": "template-market", "workspace": str(project_root)})
    config = AppConfig(Path("<template-market>"), project_root, raw, project_root)
    return EgressBroker(config)


def _configured_sources(app_config: Any) -> list[dict[str, Any]]:
    """从配置读出多市场源；无配置时返回空列表（退回单源路径）。

    worker 跑在后台线程，不能直接把 `AppConfig` 传进去——它不是线程安全的。
    所以在视图层（GUI 线程）先读出纯数据，再交给 worker。
    """
    if app_config is None:
        return []
    getter = getattr(app_config, "plugin_catalogs", None)
    if not callable(getter):
        return []
    try:
        return [dict(item) for item in (getter() or [])]
    except Exception:  # noqa: BLE001 - 配置异常按"无多源"处理，退回单源
        return []


class _TemplateCatalogWorker(BackgroundWorker):
    """后台拉取 catalog（模板页共用，仅读 templates 数组）。"""

    def __init__(
        self,
        catalog_url: str,
        local_fallback: Path,
        trust_source: str,
        cache_root: Path,
        egress: Any,
        parent: QWidget | None = None,
        *,
        sources: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(parent)
        self._catalog_url = catalog_url
        self._local_fallback = local_fallback
        self._trust_source = trust_source
        self._cache_root = cache_root
        self._egress = egress
        # 多源列表由视图层从配置读出后传入（worker 跑在后台线程，
        # 不直接持有 AppConfig —— 配置对象不是线程安全的）。
        self._sources = list(sources or [])

    def work(self) -> dict[str, Any]:
        # 配了多源就走聚合（与插件栏同语义：逐源验签、失败可见、
        # 全部失败才算整体失败）；否则退回原来的单源 + 本地兜底。
        if self._sources:
            from .market_aggregation import (
                MarketAggregationError,
                aggregate_market_catalogs,
            )

            class _Holder:
                """只提供 `plugin_catalogs()` 的极简持有者，避免把 AppConfig 带进线程。"""

                def plugin_catalogs(self_inner) -> list[dict[str, Any]]:  # noqa: N805
                    return list(self._sources)

            try:
                aggregated = aggregate_market_catalogs(
                    _Holder(),
                    trust_source=self._trust_source,
                    local_fallback=self._local_fallback,
                    cache_root=self._cache_root,
                    egress=self._egress,
                )
                aggregated["_source"] = self._catalog_url
                return aggregated
            except MarketAggregationError:
                # 聚合全失败时退回单源路径，给它最后一次机会；
                # 单源也失败则按原逻辑抛错（视图进离线态）。
                pass

        try:
            catalog = fetch_catalog_verified(
                self._catalog_url,
                self._trust_source,
                cache_path=catalog_cache_path(self._cache_root, self._catalog_url),
                egress=self._egress,
            )
            catalog["_source"] = self._catalog_url
            return catalog
        except Exception:
            if self._local_fallback.is_dir():
                local = str(self._local_fallback)
                catalog = fetch_catalog_verified(
                    local,
                    self._trust_source,
                    cache_path=catalog_cache_path(self._cache_root, local),
                )
                catalog["_source"] = str(self._local_fallback)
                return catalog
            raise


class _TemplateListingWorker(BackgroundWorker):
    def __init__(
        self, catalog_url: str, rel: str, egress: Any, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self._catalog_url = catalog_url
        self._rel = rel
        self._egress = egress

    def work(self) -> str:
        return fetch_resource(self._catalog_url, self._rel, egress=self._egress).decode("utf-8", "replace")


class _TemplateInstallWorker(BackgroundWorker):
    def __init__(
        self,
        template_id: str,
        catalog_url: str,
        dest_root: Path,
        trust_source: str,
        egress: Any,
        parent: QWidget | None = None,
        *, expected_entry_sha256: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._template_id = template_id
        self._catalog_url = catalog_url
        self._dest_root = dest_root
        self._trust_source = trust_source
        self._egress = egress
        self._expected_entry_sha256 = expected_entry_sha256

    def work(self) -> str:
        download_template_and_verify(
            self._template_id,
            self._catalog_url,
            self._dest_root,
            self._trust_source,
            egress=self._egress, expected_entry_sha256=self._expected_entry_sha256,
        )
        return self._template_id


def _template_matches(entry: dict[str, Any], query: str) -> bool:
    """模板条目是否匹配搜索词。

    匹配 **id / name / category / summary / tags**。

    与插件页 `_matches_filters` 的**共同部分**一致（都含 id/name/category/summary/tags，
    且两侧都 casefold）；差异只在**各自的专有字段**：
    插件页多 `plugin_types`、组件页多 `publisher`/`hosts` —— 那些字段在模板条目里不存在。

    ★ 2026-11-24 更正：原文写「同口径」，读起来像「字段集相同」；实际是
    「**共通字段的行为一致**」。用户在一个页面能搜到的词，在另一个页面可能搜不到，
    这是数据模型不同导致的，不是缺陷 —— 但文档不该把它说成完全一致。
    """
    parts = [
        str(entry.get("id", "")),
        str(entry.get("name", "")),
        str(entry.get("category", "")),
        str(entry.get("summary", "")),
    ]
    tags = entry.get("tags")
    if isinstance(tags, list):
        parts.extend(str(tag) for tag in tags)
    # 两侧都归一：调用方可能传入未 casefold 的词（实测漏了这条）。
    return query.casefold() in " ".join(parts).casefold()


class TemplateMarketView(WorkerOwnedWidget):
    """模板市场面板：列表 + 详情 + 安装/卸载/校验。"""

    def __init__(
        self,
        catalog_url: str,
        project_root: str | Path,
        trust_source: str,
        bundled_catalog_dir: str = "",
        parent: QWidget | None = None,
        *,
        app_config: Any = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("templateMarket")
        self.setAccessibleName(_("模板市场"))

        self._base = Path(project_root)
        self._dest_root = self._base / "templates_installed"
        self._local_fallback = self._base.parent / "OmniCrawler-market"
        self._catalog_url = catalog_url
        self._bundled_catalog_dir = bundled_catalog_dir or ""
        self._trust_source = trust_source
        # B08-002 家族：共享 EgressBroker（对齐 plugin_market），模板目录/安装均跨出口审计。
        self._egress = _market_egress(self._base)
        # 多源：从配置读出后交给 worker（worker 在后台线程，不持有 AppConfig）
        self._app_config = app_config

        self._state = "offline"
        self._catalog: dict[str, Any] | None = None
        self._selected_id: str | None = None
        self._auto_loaded = False
        self._catalog_worker: _TemplateCatalogWorker | None = None
        self._listing_worker: _TemplateListingWorker | None = None
        self._listing_generation = 0
        self._install_worker: _TemplateInstallWorker | None = None

        self._setup_ui()
        self._apply_style()
        ThemeManager.instance().theme_changed.connect(self._apply_style)

    # ── UI ───────────────────────────────────────────────
    def _setup_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(10)

        top_bar = QHBoxLayout()
        self._status_indicator = StatusIndicator(size=12)
        top_bar.addWidget(self._status_indicator)
        self._status_label = QLabel(_("未连接"))
        self._status_label.setObjectName("mutedLabel")
        top_bar.addWidget(self._status_label)
        top_bar.addStretch(1)
        self._refresh_btn = QPushButton(_("刷新"))
        self._refresh_btn.clicked.connect(self.refresh)
        top_bar.addWidget(self._refresh_btn)
        root.addLayout(top_bar)

        splitter = QSplitter()
        splitter.setOrientation(Qt.Orientation.Horizontal)

        list_panel = QFrame()
        list_panel.setProperty("card", True)
        list_layout = QVBoxLayout(list_panel)
        list_layout.setContentsMargins(10, 10, 10, 10)
        list_header = QLabel(_("市场模板"))
        list_header.setObjectName("sectionSubtitle")
        list_layout.addWidget(list_header)
        # 与插件页对齐：模板也要能搜索过滤。条目会随市场增长，
        # 只能靠滚动的列表在几十个模板时就不好用了。
        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText(_("按名称、ID、分类或标签搜索…"))
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._populate_list)
        list_layout.addWidget(self._search_edit)
        self._list = QListWidget()
        self._list.setAlternatingRowColors(True)
        self._list.currentItemChanged.connect(self._on_selection_changed)
        list_layout.addWidget(self._list, 1)
        # V2：空态统一 —— 列表为空时显示统一空态（两者互斥，不并排出现）
        self._empty_state = EmptyState(
            icon="🧩",
            title=_("尚未加载模板目录"),
            description=_("点「刷新」获取市场模板。"),
        )
        list_layout.addWidget(self._empty_state, 1)
        sync_list_empty_state(self._list, self._empty_state)
        splitter.addWidget(list_panel)

        detail_panel = QFrame()
        detail_panel.setProperty("card", True)
        detail_layout = QVBoxLayout(detail_panel)
        detail_layout.setContentsMargins(12, 12, 12, 12)
        self._detail_name = QLabel(_("未选择模板"))
        self._detail_name.setObjectName("detailTitle")
        detail_layout.addWidget(self._detail_name)
        self._detail_meta = QLabel("")
        self._detail_meta.setObjectName("mutedLabel")
        self._detail_meta.setWordWrap(True)
        detail_layout.addWidget(self._detail_meta)
        self._detail_summary = QLabel("")
        self._detail_summary.setWordWrap(True)
        detail_layout.addWidget(self._detail_summary)
        self._detail_listing = QTextEdit()
        self._detail_listing.setReadOnly(True)
        self._detail_listing.setMinimumHeight(140)
        detail_layout.addWidget(self._detail_listing, 1)

        btn_row = QHBoxLayout()
        self._install_btn = QPushButton(_("安装"))
        self._install_btn.setProperty("primary", True)
        self._install_btn.clicked.connect(self._on_install)
        btn_row.addWidget(self._install_btn)
        self._uninstall_btn = QPushButton(_("卸载"))
        self._uninstall_btn.clicked.connect(self._on_uninstall)
        btn_row.addWidget(self._uninstall_btn)
        self._verify_btn = QPushButton(_("校验"))
        self._verify_btn.clicked.connect(self._on_verify)
        btn_row.addWidget(self._verify_btn)
        self._trial_btn = QPushButton(_("试用固定样本"))
        self._trial_btn.clicked.connect(self._preview_sample)
        btn_row.addWidget(self._trial_btn)
        btn_row.addStretch(1)
        detail_layout.addLayout(btn_row)
        splitter.addWidget(detail_panel)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter, 1)

        self._footer = QLabel(_("安装后由模板库自动发现（templates_installed/）。"))
        self._footer.setObjectName("mutedLabel")
        self._footer.setWordWrap(True)
        root.addWidget(self._footer)

        self._update_action_buttons()

    def _apply_style(self, *_args: Any) -> None:
        t = ThemeManager.instance().tokens
        self.setStyleSheet(f"""
                      QListWidget {{
                border: 1px solid {t.border};
                border-radius: {RADIUS["sm"]}px;
                padding: 4px;
                background: {t.surface};
            }}
            QListWidget::item {{ padding: 6px 8px; border-radius: 4px; }}
            QListWidget::item:selected {{ background: {t.primary}22; color: {t.text}; }}
            QTextEdit {{
                border: 1px solid {t.border};
                border-radius: {RADIUS["sm"]}px;
                padding: 8px;
                background: {t.surface};
                font-family: {FONT_FAMILY_MONO};
                font-size: {scaled_font_px("small")}px;
            }}
        """)

    # ── 生命周期 ────────────────────────────────────────
    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        if not self._auto_loaded:
            self._auto_loaded = True
            self.refresh()

    # ── 数据 ────────────────────────────────────────────
    def refresh(self) -> None:
        if self._worker_shutdown_requested:
            return
        catalog_url = self._catalog_url or (self._bundled_catalog_dir or str(self._local_fallback))
        self._state = "loading"
        self._status_indicator.state = "running"
        self._status_label.setText(_("正在拉取..."))
        self._refresh_btn.setEnabled(False)
        if not self._list.count():
            self._empty_state.set_message("🧩", _("正在加载模板目录"))
        self._catalog_worker = _TemplateCatalogWorker(
            catalog_url,
            self._local_fallback,
            self._trust_source,
            self._base / ".omnicrawler" / "catalog-cache",
            self._egress,
            parent=self,
            sources=_configured_sources(self._app_config),
        )
        self._catalog_worker.succeeded.connect(self._on_catalog_loaded)
        self._catalog_worker.failed.connect(self._on_catalog_error)
        self._catalog_worker.finished.connect(self._catalog_worker.deleteLater)
        self._catalog_worker.start()

    def _on_catalog_loaded(self, catalog: dict[str, Any]) -> None:
        if self._worker_shutdown_requested:
            return
        self._catalog = catalog
        self._state = "ready"
        self._status_indicator.state = "finished"
        from .market_aggregation import catalog_connectivity, catalog_connectivity_label

        self._status_label.setText(catalog_connectivity_label(catalog_connectivity(catalog)))
        self._refresh_btn.setEnabled(True)
        self._populate_list()

    def _on_catalog_error(self, msg: str) -> None:
        if self._worker_shutdown_requested:
            return
        self._state = "offline"
        self._status_indicator.state = "error"
        self._status_label.setText(_("离线"))
        self._refresh_btn.setEnabled(True)
        self._footer.setText(_("无法连接模板目录：{0}").format(msg.split(chr(10))[0]))
        self._populate_list()

    def _populate_list(self) -> None:
        previous_key = row_key(self._list.currentItem())
        self._list.blockSignals(True)
        self._list.clear()
        templates = (self._catalog or {}).get("templates", []) if self._catalog else []
        query = self._search_edit.text().strip().casefold() if hasattr(self, "_search_edit") else ""
        for entry in templates:
            tid = entry.get("id", "")
            name = entry.get("name", tid)
            if query and not _template_matches(entry, query):
                continue
            version = entry.get("version", "")
            installed = self._is_installed(tid)
            label = f"{name}  v{version}" if version else name
            item = catalog_row(label, entry)
            if installed:
                item.setText(f"✓ {item.text()}")
            self._list.addItem(item)
        self._list.blockSignals(False)
        if sync_list_empty_state(self._list, self._empty_state):
            restored = restore_row(self._list, previous_key)
            self._list.setCurrentRow(restored if restored is not None else 0)
        else:
            if templates and query:
                self._empty_state.set_message("🔎", _("没有匹配的模板"), _("换个关键词，或清空搜索查看全部模板。"))
            elif self._state == "offline":
                self._empty_state.set_message("🧩", _("模板目录不可用"), _("检查市场源是否可达，或点「刷新」重新拉取。"))
            elif self._state == "loading":
                self._empty_state.set_message("🧩", _("正在加载模板目录"))
            else:
                self._empty_state.set_message("🧩", _("暂无市场模板"), _("当前目录尚未提供模板。"))
            self._show_detail(None)

    def _on_selection_changed(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        self._show_detail(current.data(Qt.ItemDataRole.UserRole) if current is not None else None)

    def _show_detail(self, template_id: str | None) -> None:
        self._listing_generation += 1
        generation = self._listing_generation
        self._selected_id = template_id
        if not template_id:
            self._detail_name.setText(_("未选择模板"))
            self._detail_meta.setText("")
            self._detail_summary.setText("")
            self._detail_listing.setText("")
            self._update_action_buttons()
            return
        entry = self._entry_of(template_id)
        name = (entry or {}).get("name", template_id)
        version = (entry or {}).get("version", "")
        publisher = (entry or {}).get("publisher", "")
        category = (entry or {}).get("category", "")
        compat = (entry or {}).get("compatible_core", "")
        summary = (entry or {}).get("summary", "")
        self._detail_name.setText(name)
        self._detail_meta.setText(" · ".join(p for p in [f"v{version}", publisher, category, compat] if p))
        self._detail_summary.setTextFormat(Qt.TextFormat.PlainText)
        self._detail_summary.setText(summary + "\n\n" + describe_card(entry or {}))
        self._detail_listing.setText(
            _(
                "（加载功能说明中...）"
                if entry and entry.get("description_file")
                else "（该模板未提供功能说明）"
            )
        )
        self._update_action_buttons()

        if entry and entry.get("description_file"):
            try:
                source = selected_catalog_url(self._catalog or {}, entry, self._catalog_url)
            except ValueError:
                self._on_listing_error(generation)
                return
            if source:
                self._listing_worker = _TemplateListingWorker(
                    source, entry["description_file"], self._egress, parent=self
                )
                self._listing_worker.succeeded.connect(
                    lambda text, request=generation: self._on_listing_loaded(request, text)
                )
                self._listing_worker.failed.connect(lambda _e, request=generation: self._on_listing_error(request))
                self._listing_worker.finished.connect(self._listing_worker.deleteLater)
                self._listing_worker.start()
            else:
                self._on_listing_error(generation)

    def _on_listing_loaded(self, generation: int, text: str) -> None:
        if not self._worker_shutdown_requested and generation == self._listing_generation:
            self._detail_listing.setText(text)

    def _on_listing_error(self, generation: int) -> None:
        if not self._worker_shutdown_requested and generation == self._listing_generation:
            self._detail_listing.setText(_("（功能说明加载失败）"))

    # ── 操作 ────────────────────────────────────────────
    def _on_install(self) -> None:
        if self._worker_shutdown_requested:
            return
        tid = self._selected_id
        if not tid or self._state != "ready":
            ToastManager.instance().warning(_("请先联网刷新并选择模板"))
            return
        from .market_aggregation import selected_install_source

        entry = self._entry_of(tid)
        if entry is None:
            ToastManager.instance().warning(_("目录中找不到所选模板"))
            return
        status, detail = catalog_compatibility(entry, tombstones=(self._catalog or {}).get("tombstones"), item_id=tid)
        if status in {"incompatible", "blocked"}:
            ToastManager.instance().warning(detail)
            return
        try:
            source, trust, identity = selected_install_source(
                self._catalog or {}, entry, _configured_sources(self._app_config),
                self._catalog_url, self._trust_source,
            )
        except ValueError as exc:
            ToastManager.instance().warning(str(exc))
            return
        self._install_btn.setEnabled(False)
        self._footer.setText(_(f"正在下载并校验 {tid} ..."))
        self._install_worker = _TemplateInstallWorker(
            tid, source, self._dest_root, trust, self._egress, parent=self,
            expected_entry_sha256=identity,
        )
        self._install_worker.succeeded.connect(self._on_installed)
        self._install_worker.failed.connect(self._on_install_error)
        self._install_worker.finished.connect(self._install_worker.deleteLater)
        self._install_worker.start()

    def _on_installed(self, template_id: str) -> None:
        if self._worker_shutdown_requested:
            return
        ToastManager.instance().success(_(f"已安装并校验通过：{template_id}"))
        self._footer.setText(_(f"已安装 {template_id}（templates_installed/ 将被模板库自动发现）"))
        self._populate_list()
        self._update_action_buttons()

    def _on_install_error(self, msg: str) -> None:
        if self._worker_shutdown_requested:
            return
        ToastManager.instance().error(_(f"安装失败：{msg.split(chr(10))[0]}"))
        self._footer.setText(_(f"安装失败：{msg.split(chr(10))[0]}"))
        self._update_action_buttons()

    def _on_uninstall(self) -> None:
        tid = self._selected_id
        if not tid or not self._is_installed(tid):
            ToastManager.instance().warning(_("未选择已安装模板"))
            return
        reply = QMessageBox.question(
            self,
            _("卸载模板"),
            _(f"确定卸载模板 {tid}？\n将从 {self._dest_root / tid} 移除。"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        from ..core.local_installation import remove_installed_tree

        try:
            pending = remove_installed_tree(self._dest_root, self._dest_root / tid)
        except (OSError, ValueError) as exc:
            ToastManager.instance().error(_("卸载失败：{0}").format(exc))
            self._update_action_buttons()
            return
        ToastManager.instance().success(_(f"已卸载：{tid}"))
        if pending:
            ToastManager.instance().warning(_("已卸载；隔离文件有待清理：{0}").format(pending))
        self._populate_list()
        self._update_action_buttons()

    def _preview_sample(self) -> None:
        from ...services.market_template_trial import preview_sample, write_new_draft
        from .market_aggregation import selected_install_source
        from .template_parameters import TemplateParametersDialog

        tid = self._selected_id
        entry = self._entry_of(tid) if tid else None
        if not tid or not entry or catalog_compatibility(
            entry, tombstones=(self._catalog or {}).get("tombstones"), item_id=tid
        )[0] != "compatible":
            return
        try:
            _source, trust, _entry_identity = selected_install_source(
                self._catalog or {}, entry, _configured_sources(self._app_config),
                self._catalog_url, self._trust_source,
            )
            catalog, record, evidence = preview_sample(self._dest_root / tid, entry, trust)
            if not evidence["ok"]:
                ToastManager.instance().warning(_("固定样本与预期结果不一致，未创建草稿"))
                return
            preview = QMessageBox(self)
            preview.setWindowTitle(_("固定样本通过"))
            preview.setText(_("离线样本核对通过（{0} 条记录），没有访问网站。").format(evidence["actual_records"]))
            preview.setInformativeText(_("可展开查看最多 5 条样例，再决定是否填写参数并另存新草稿。"))
            preview.setDetailedText(evidence["preview"])
            preview.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            preview.setDefaultButton(QMessageBox.StandardButton.No)
            if preview.exec() != QMessageBox.StandardButton.Yes:
                return
            values = {}
            if record.metadata.placeholders:
                dialog = TemplateParametersDialog(record.metadata.placeholders, {}, self)
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                values = dialog.values()
            rendered = catalog.render(record, values, strict=True)
            target, _selected_filter = QFileDialog.getSaveFileName(self, _("另存为新草稿"), "", "YAML (*.yaml *.yml)")
            if target:
                write_new_draft(Path(target), rendered)
                ToastManager.instance().success(_("模板草稿已另存；当前任务未改动"))
        except Exception as exc:
            ToastManager.instance().warning(_("无法完成模板试用：{0}").format(type(exc).__name__))

    def _on_verify(self) -> None:
        tid = self._selected_id
        if not tid or not self._is_installed(tid):
            ToastManager.instance().warning(_("未选择已安装模板"))
            return
        ok, reason = verify_market_installation(
            self._dest_root, tid, template=True, default_trust=self._trust_source,
            default_sources=(self._catalog_url, str(self._local_fallback), self._bundled_catalog_dir),
            configured_sources=_configured_sources(self._app_config),
        )
        (ToastManager.instance().success if ok else ToastManager.instance().error)(
            _(f"{tid} 模板校验{'通过' if ok else '失败'}：{reason}")
        )

    # ── 辅助 ────────────────────────────────────────────
    def _is_installed(self, template_id: str) -> bool:
        target = self._dest_root / template_id
        return (target / "template.yaml").is_file() and (target / "template.yaml.sig").is_file()

    def _entry_of(self, template_id: str) -> dict[str, Any] | None:
        if not self._catalog:
            return None
        return entry_for_row(self._catalog.get("templates", []), self._list.currentItem(), template_id)

    def _update_action_buttons(self) -> None:
        tid = self._selected_id
        installed = self._is_installed(tid) if tid else False
        can_network = self._state == "ready"
        entry = self._entry_of(tid) if tid else None
        status, detail = catalog_compatibility(entry or {}, tombstones=(self._catalog or {}).get("tombstones"), item_id=tid)
        blocked = status in {"incompatible", "blocked"}
        self._install_btn.setEnabled(bool(entry) and can_network and not blocked)
        self._install_btn.setToolTip(detail if blocked else "")
        self._install_btn.setText(_("安装所选版本") if installed else _("安装"))
        self._uninstall_btn.setEnabled(installed)
        self._verify_btn.setEnabled(installed)
        from ...services.market_template_trial import sample_preview_kind
        if not installed or not tid or not entry:
            notice = _("安装已签名的模板后可试用固定样本")
        elif status != "compatible":
            notice = detail
        else:
            kind = sample_preview_kind(self._dest_root / tid)
            notice = {
                "builtin_processor": "",
                "specialized": _("附有专项离线样本，不能在此使用内置 HTML/JSON 预览；请按模板说明进行专项验收"),
                "missing": _("没有固定样本，只能查看说明"),
                "invalid": _("固定样本声明无效或不受支持，不能预览"),
            }[kind]
        self._trial_btn.setEnabled(not notice)
        self._trial_btn.setToolTip(notice)
