"""OmniCrawler 市场面板 — 策展式插件分发 GUI。

联网后从 ``catalog_url`` 拉取审核通过的插件目录，展示名称/版本/说明，
用户按需下载安装；每份插件均经 ed25519 离线验签（fail-closed）后才落盘到
``plugins_installed/``。离线时仅展示已安装列表并禁用联网操作。安装不等于启用；新项目通过
``enabled_market_plugins`` 显式选择后，运行时才会加载。

设计约束（见 docs/ADR-001-plugin-catalog.md）：
- 仅联网时从远程拉取；远程失败可回退到本地 ``OmniCrawler-market/``（开发态便利）。
- 所有下载均用打包内的信任根公钥验签，绝不信任网络本身。
- 安装目录 ``plugins_installed/<id>/`` 位于默认扫描范围，但显式启用白名单仍是执行前置条件。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from ...core.config import DEFAULTS
from ...plugins.plugins import OFFICIAL_PLUGIN_TYPES
from ..core.worker_owned_widget import WorkerOwnedWidget
from ..design_system import FONT_FAMILY_MONO, RADIUS, ThemeManager, scaled_font_px
from ..i18n import _
from ..widgets.status_indicator import StatusIndicator
from ..widgets.toast import ToastManager
from .plugin_market_actions import MarketActionsMixin
from .plugin_market_browse import MarketBrowseMixin
from .plugin_market_catalog import MarketCatalogMixin
from .plugin_market_install import MarketInstallMixin
from .plugin_market_logic import (
    _CATALOG_PURPOSE as _CATALOG_PURPOSE,
)
from .plugin_market_logic import (
    _TYPE_LABELS,
    _market_egress,
    _project_root_of,
)
from .plugin_market_logic import (
    _compatibility as _compatibility,
)
from .plugin_market_logic import (
    _entry_plugin_types as _entry_plugin_types,
)
from .plugin_market_logic import (
    _entry_strings as _entry_strings,
)
from .plugin_market_logic import (
    _install_block_reason as _install_block_reason,
)
from .plugin_market_logic import (
    _install_review_text as _install_review_text,
)
from .plugin_market_logic import (
    _permission_risk as _permission_risk,
)
from .plugin_market_logic import (
    _version_tuple as _version_tuple,
)
from .plugin_market_workers import (
    _CatalogWorker,
    _DependencyScanWorker,
    _InstallWorker,
    _ListingWorker,
)

LOGGER = logging.getLogger(__name__)


# ── 后台任务 ─────────────────────────────────────────────────────


# ── 视图 ──────────────────────────────────────────────────────────
class MarketView(
    MarketCatalogMixin, MarketInstallMixin, MarketBrowseMixin, MarketActionsMixin, WorkerOwnedWidget
):
    """策展式OmniCrawler 市场面板。

    状态: offline | loading | ready | error
    """

    installation_completed = Signal(str)
    activation_requested = Signal(str)
    deactivation_requested = Signal(str)
    uninstall_completed = Signal(str)

    def __init__(
        self,
        project_root: str | Path | None = None,
        parent: QWidget | None = None,
        app_config: Any | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("pluginMarket")
        self.setAccessibleName(_("OmniCrawler 市场"))

        base = _project_root_of(project_root)
        self._base = base
        self._app_config = app_config
        self._dest_root = base / "plugins_installed"
        self._local_fallback = base.parent / "OmniCrawler-market"
        self._pending_app_config: Any | None = None
        self._configure_app_config(app_config)

        self._state = "offline"
        self._catalog: dict[str, Any] | None = None
        self._selected_id: str | None = None
        self._enabled_plugin_ids: set[str] = set()
        self._auto_loaded = False
        self._catalog_worker: _CatalogWorker | None = None
        self._listing_worker: _ListingWorker | None = None
        self._listing_generation = 0
        self._install_worker: _InstallWorker | None = None
        # 决策四「打开即检测」：已装插件的只读依赖状态（后台填充，缺依赖只画徽标）
        self._dependency_worker: _DependencyScanWorker | None = None
        self._dependency_status: dict[str, Any] = {}

        self._setup_ui()
        self._apply_style()
        ThemeManager.instance().theme_changed.connect(self._apply_style)

    def set_app_config(self, config: Any) -> None:
        """Defer changed project policy until the next catalog operation."""
        current = self._pending_app_config if self._pending_app_config is not None else self._app_config
        if current is None or self._catalog_policy(current) != self._catalog_policy(config):
            self._pending_app_config = config
            self._auto_loaded = False
        elif self._pending_app_config is not None:
            self._pending_app_config = config
        else:
            self._app_config = config

    @staticmethod
    def _catalog_policy(config: Any) -> tuple[Any, ...]:
        plugins = config.section("plugins")
        return (str(config.root), str(config.workspace), config.section("http"), config.section("egress"),
                {key: plugins.get(key) for key in ("catalog_url", "catalogs", "trust_public_key", "bundled_catalog_dir")})

    def _consume_app_config(self) -> None:
        config = self._pending_app_config
        if config is not None:
            self._pending_app_config = None
            self._configure_app_config(config)

    def _configure_app_config(self, app_config: Any | None) -> None:
        base = self._base
        self._app_config = app_config
        self._egress = _market_egress(base, app_config)
        # 目录源与信任根优先取用户项目配置（#74 §4：此前读死内置 DEFAULTS，
        # 用户既换不了镜像、也用不上自己的 http.proxy/egress 设置）；
        # 独立打开市场视图（无项目配置）时退回内置默认。
        user_plugins = (
            app_config.section("plugins")
            if app_config is not None and hasattr(app_config, "section")
            else {}
        )
        plugins_cfg = user_plugins or (
            DEFAULTS.get("plugins", {}) if isinstance(DEFAULTS.get("plugins"), dict) else {}
        )
        if not isinstance(plugins_cfg, dict):
            plugins_cfg = {}
        self._catalog_url: str = str(plugins_cfg.get("catalog_url", ""))
        # #77 Phase 1：多索引清单（未配置 catalogs 时由 catalog_url 派生唯一官方源）
        # ★ 2026-12-01：市场源是**应用级**配置（与应用绑定，不绑任务），
        #   与项目配置里的 plugins.catalogs 合并；同 URL 以应用级优先。
        #   这样用户换项目不必重配源，老项目配置也不会突然失效。
        from ...services.app_market_sources import load_app_sources, merge_sources

        project_sources: list[dict[str, Any]] = (
            list(app_config.plugin_catalogs)
            if app_config is not None and hasattr(app_config, "plugin_catalogs")
            else []
        )
        self._catalog_sources: list[dict[str, Any]] = merge_sources(
            load_app_sources(), project_sources
        )
        self._bundled_catalog_dir: str = str(plugins_cfg.get("bundled_catalog_dir", ""))
        trust_cfg = plugins_cfg.get("trust_public_key", "")
        if trust_cfg:
            self._trust_source = str(trust_cfg)
        else:
            self._trust_source = str(base / "configs" / "plugin_trust.pub.pem")


    def _open_sources_dialog(self) -> None:
        """打开「市场索引源管理」；关掉后重新聚合。

        ★ 2026-12-01 行为变更：**不需要先有已保存的项目配置**。

        用户实测反馈（原文）：「点击管理员时，并没有弹出任何和这个市场源有关的
        界面，而是弹出来一条提示，请配置什么什么东西。但是市场源理论上来说应该
        和草稿不一样，它不是绑定到单个任务上的，应该和应用绑定。」

        这条判断是对的。市场源决定「去哪些仓库找插件」，与「某个任务抓哪个站点」
        无关；把它强行绑在项目配置上，导致**没存过项目就连源管理窗口都打不开**。

        现在：源落应用级文件（``services/app_market_sources``），项目配置只作为
        兼容来源参与合并。有项目时把路径一并交给对话框（老配置仍可读到）；
        没有项目也能打开、也能改 —— 改的是应用级文件。
        """
        from .market_sources_dialog import MarketSourcesDialog

        config_path = getattr(self._app_config, "path", None)
        # 项目配置还没落盘时传 None：对话框走应用级路径，而不是直接拒开。
        if config_path is not None and not Path(config_path).exists():
            config_path = None

        dialog = MarketSourcesDialog(config_path, self)
        dialog.exec()
        # 源变了 ⇒ 重新取一次配置里的清单并刷新（聚合结果随之变化）
        try:
            config = self._app_config
            self._catalog_sources = list(config.plugin_catalogs) if config is not None else []
        except Exception:  # noqa: BLE001 - 配置读失败不应阻塞刷新
            self._catalog_sources = []
        self.refresh()

    def _on_kernel_selected(self, family: str) -> None:
        """把用户在「浏览器内核」页选的引擎族写进**项目配置**并落盘。

        ★ 为什么需要这一步：内核页只把选择写进 QSettings（那是**本机偏好**），
        而 ``resolve_browser_runtime()` 读的是项目配置的 ``browser.kernel_family`。
        不写进项目配置，用户在界面上「换了内核」对抓取**从未生效**。

        ★ 为什么写项目配置而不是让抓取去读 QSettings：同一份项目配置要能在
        CLI / 另一台机器上复现同一次抓取；把「渲染引擎」这种影响产物的选择
        留在本机偏好里，会让同一条命令在两台机器上跑出不同结果。
        """
        config = self._app_config
        if config is None:
            ToastManager.instance().info(_("未加载项目配置，内核选择只在本次会话生效"))
            return
        config_path = getattr(config, "path", None)
        browser = config.passthrough.setdefault("browser", {})
        if not isinstance(browser, dict):
            browser = config.passthrough["browser"] = {}
        browser["kernel_family"] = str(family or "")
        if config_path is None:
            # 新建项目尚未保存：内存里已经生效（本轮抓取用得上），落盘等用户保存。
            ToastManager.instance().info(_("内核已切换（项目尚未保存，保存后持久化）"))
            return
        try:
            from ..core.config_serializer import save_yaml

            save_yaml(config, Path(config_path))
        except Exception as exc:  # noqa: BLE001 - 保存失败不该打断切换
            ToastManager.instance().warning(_("内核已切换，但配置保存失败：{error}").format(error=exc))
            return
        ToastManager.instance().success(_("内核已切换并写入项目配置"))

    @property
    def installed_root(self) -> Path:
        """Directory containing installed market plugins for this project."""
        return self._dest_root

    @property
    def trust_source(self) -> str:
        """Trust root used for installed market plugin verification."""
        return self._trust_source

    # ── UI 搭建 ────────────────────────────────────────────────
    def _setup_ui(self) -> None:
        # ★ 2026-12-01：整页包进 QScrollArea。
        #
        # 实测（offscreen）：本页 minimumSizeHint 曾达到 **1163px**，而主窗口默认
        # 1180 - 导航 190 = **990px** 可用宽度 ⇒ 默认窗口一打开右侧就被裁掉 173px，
        # 且因为不在滚动容器里，**没有任何办法看到被裁的部分**（连横向滚动条都没有）。
        # 125% 字号下更糟（1355 vs 990）。
        #
        # 先把按钮行 / 筛选行从单行改成网格（这是宽度主因），再把页面放进滚动容器
        # 兜底：字号放大到 150% 时内容仍按自然宽度呈现，用户可横向滚动，
        # 而不是被静默截断。与 login_session 页的处理方式一致。
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        scroll.setAccessibleName(_("市场，可滚动"))

        content = QWidget()
        outer.addWidget(scroll)
        scroll.setWidget(content)

        root = QVBoxLayout(content)
        root.setContentsMargins(24, 20, 24, 20)
        root.setSpacing(14)

        title = QLabel(_("市场"))
        # ★ 2026-12-01：这里原来用 homeTitle —— 但 homeTitle 是**首页 hero**（34px），
        # 而本页要的是**页面标题**（22px）。同一 objectName 承担两种层级，结果是
        # 市场页标题比其它页大一圈，且与 identity_welcome 的用法互相冲突。
        # 改用全局已定义的 pageTitle，语义与视觉层级都对齐。
        title.setObjectName("pageTitle")
        root.addWidget(title)

        from .component_manager import ComponentManagerPanel
        from .market_home import build_market_home_tabs
        from .template_market import TemplateMarketView

        self._tabs = QTabWidget()
        self._tabs.setObjectName("marketTabs")
        market_pane = QWidget()
        market_layout = QVBoxLayout(market_pane)
        market_layout.setContentsMargins(0, 0, 0, 0)
        market_tabs = QTabWidget()
        plugin_pane = QWidget()
        self._build_plugin_pane(plugin_pane)
        market_tabs.addTab(plugin_pane, _("插件"))
        self._template_market = TemplateMarketView(
            self._catalog_url, self._base, self._trust_source,
            bundled_catalog_dir=self._bundled_catalog_dir, parent=self,
            app_config=self._app_config,
        )
        market_tabs.addTab(self._template_market, _("模板"))
        # 条目 10：组件管理与插件/模板并列。组件操作此前散落在「任务工具 →
        # 可选组件」与「环境与依赖」两处，用户找不到；这里只做**合并**，
        # 动作仍走既有的 services.component_tools。
        # 组件面板同样需要 catalog 上下文：它下面有「市场」与「已安装」两块，
        # 前者拉 catalog 浏览 recipe，后者走既有的离线 zip 导入。
        self._component_manager = ComponentManagerPanel(
            self,
            catalog_url=self._catalog_url,
            base=self._base,
            trust_source=self._trust_source,
            app_config=self._app_config,
            bundled_catalog_dir=self._bundled_catalog_dir,
        )
        # ★ 2026-11-29：``kernel_selected`` 此前**没有任何最终消费者** ——
        #   用户在「浏览器内核」页选了 firefox 之后，选择只写进 QSettings
        #   （``browser/kernel_family``），而真正决定 launch 引擎的
        #   ``resolve_browser_runtime()` 读的是**项目配置** ``browser.kernel_family`。
        #   两者是不同的存储，于是「换了内核」对抓取从未生效。
        #
        #   这里把信号接到「写进当前项目配置并落盘」。与 ``_manage_sources`` 的
        #   处理方式一致：**必须有点落盘的配置路径**，否则给出可操作提示而不是静默。
        self._component_manager.kernel_selected.connect(self._on_kernel_selected)
        market_tabs.addTab(self._component_manager, _("组件"))
        market_layout.addWidget(market_tabs)
        self._tabs.addTab(market_pane, _("市场"))
        build_market_home_tabs(self._base, self._tabs)
        root.addWidget(self._tabs, 1)

    def _build_plugin_pane(self, pane: QWidget) -> None:
        root = QVBoxLayout(pane)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(14)

        subtitle = QLabel(
            _("审核通过的插件，联网后按需下载安装。每份插件均经 ed25519 签名校验，安装后自动加载。")
        )
        subtitle.setObjectName("sectionSubtitle")
        subtitle.setWordWrap(True)
        root.addWidget(subtitle)

        # ── 顶部状态栏 ──
        top_bar = QHBoxLayout()
        self._status_indicator = StatusIndicator(size=14)
        top_bar.addWidget(self._status_indicator)
        self._status_label = QLabel(_("未连接"))
        self._status_label.setObjectName("mutedLabel")
        top_bar.addWidget(self._status_label)

        top_bar.addStretch(1)

        self._source_label = QLabel("")
        self._source_label.setObjectName("mutedLabel")
        self._source_label.setWordWrap(False)
        top_bar.addWidget(self._source_label)

        self._identity_btn = QPushButton(_("身份与信任"))
        self._identity_btn.clicked.connect(self._open_identity_dialog)
        top_bar.addWidget(self._identity_btn)

        self._sources_btn = QPushButton(_("管理源…"))
        self._sources_btn.setAccessibleName(_("管理市场索引源"))
        self._sources_btn.clicked.connect(self._open_sources_dialog)
        top_bar.addWidget(self._sources_btn)
        self._refresh_btn = QPushButton(_("刷新"))
        self._refresh_btn.clicked.connect(self.refresh)
        top_bar.addWidget(self._refresh_btn)
        root.addLayout(top_bar)

        # ── 主体：左列表 + 右详情 ──
        splitter = QSplitter()
        splitter.setOrientation(Qt.Orientation.Horizontal)

        # 左：插件列表
        list_panel = QFrame()
        list_panel.setProperty("card", True)
        list_layout = QVBoxLayout(list_panel)
        list_layout.setContentsMargins(12, 12, 12, 12)

        list_header = QLabel(_("可用插件"))
        list_header.setObjectName("sectionSubtitle")
        list_layout.addWidget(list_header)

        self._search_edit = QLineEdit()
        self._search_edit.setPlaceholderText(_("搜索名称、分类、标签或扩展点"))
        self._search_edit.setClearButtonEnabled(True)
        self._search_edit.textChanged.connect(self._populate_list)
        list_layout.addWidget(self._search_edit)

        # ★ 2026-12-01：三个筛选下拉原来是**一行** QHBoxLayout，每个最小宽度
        #   110 / 110 / 96（下拉框按最长条目算最小宽度）⇒ 合计 316 + 间距，
        #   把左栏最小宽度顶到 354px。窄窗口下这一行会先被挤压再溢出。
        #   改成两行网格：类型单独一行，模式 + 风险并排，最小宽度降到约 230px。
        filters = QGridLayout()
        self._type_filter = QComboBox()
        self._type_filter.addItem(_("全部类型"), "")
        for plugin_type in sorted(OFFICIAL_PLUGIN_TYPES):
            self._type_filter.addItem(_TYPE_LABELS.get(plugin_type, plugin_type), plugin_type)
        self._type_filter.currentIndexChanged.connect(self._populate_list)
        filters.addWidget(self._type_filter, 0, 0, 1, 2)
        self._mode_filter = QComboBox()
        self._mode_filter.addItem(_("全部模式"), "")
        self._mode_filter.addItem(_("隔离运行"), "subprocess")
        self._mode_filter.addItem(_("进程内运行"), "in_process")
        self._mode_filter.currentIndexChanged.connect(self._populate_list)
        filters.addWidget(self._mode_filter, 1, 0)
        self._risk_filter = QComboBox()
        self._risk_filter.addItem(_("全部风险"), "")
        self._risk_filter.addItem(_("低风险"), "low")
        self._risk_filter.addItem(_("需授权"), "medium")
        self._risk_filter.addItem(_("高风险"), "high")
        self._risk_filter.currentIndexChanged.connect(self._populate_list)
        filters.addWidget(self._risk_filter, 1, 1)
        list_layout.addLayout(filters)

        self._list = QListWidget()
        self._list.setAlternatingRowColors(True)
        self._list.currentItemChanged.connect(self._on_selection_changed)
        list_layout.addWidget(self._list, 1)
        splitter.addWidget(list_panel)

        # 右：详情
        detail_panel = QFrame()
        detail_panel.setProperty("card", True)
        detail_layout = QVBoxLayout(detail_panel)
        detail_layout.setContentsMargins(14, 14, 14, 14)

        self._detail_name = QLabel(_("未选择插件"))
        self._detail_name.setObjectName("detailTitle")
        detail_layout.addWidget(self._detail_name)

        self._detail_meta = QLabel("")
        self._detail_meta.setObjectName("mutedLabel")
        self._detail_meta.setWordWrap(True)
        detail_layout.addWidget(self._detail_meta)

        self._detail_tags = QLabel("")
        self._detail_tags.setObjectName("tagLabel")
        self._detail_tags.setWordWrap(True)
        detail_layout.addWidget(self._detail_tags)

        self._detail_capabilities = QLabel("")
        self._detail_capabilities.setObjectName("capabilityLabel")
        self._detail_capabilities.setWordWrap(True)
        detail_layout.addWidget(self._detail_capabilities)

        # ★ 永不折叠（§10.5）：capabilities 里的权限风险与审核状态永远直接可见；
        #   技术细节（哈希/约束/完整清单）默认折叠，用户主动展开才显示。
        self._tech_toggle = QPushButton(_("显示技术细节"))
        self._tech_toggle.setObjectName("techToggle")
        self._tech_toggle.setCheckable(True)
        self._tech_toggle.toggled.connect(self._toggle_technical)
        detail_layout.addWidget(self._tech_toggle)

        self._detail_technical = QLabel("")
        self._detail_technical.setObjectName("technicalLabel")
        self._detail_technical.setWordWrap(True)
        self._detail_technical.hide()  # 默认折叠
        detail_layout.addWidget(self._detail_technical)

        self._detail_summary = QLabel("")
        self._detail_summary.setWordWrap(True)
        detail_layout.addWidget(self._detail_summary)

        listing_header = QLabel(_("功能说明"))
        listing_header.setObjectName("sectionSubtitle")
        detail_layout.addWidget(listing_header)

        self._detail_listing = QTextEdit()
        self._detail_listing.setReadOnly(True)
        self._detail_listing.setMinimumHeight(160)
        detail_layout.addWidget(self._detail_listing, 1)

        # 操作按钮
        #
        # ★ 2026-12-01：这里原来是**一行** QHBoxLayout 塞 7 个按钮（安装 / 卸载 /
        #   从本地目录安装… / 切换市场源… / 启用到当前项目 / 在当前项目禁用 / 校验）。
        #   实测这几个按钮的**最小宽度合计约 632px**，而详情面板在默认窗口
        #   （1180 宽 - 190 导航 = 990）下只有 628px ⇒ 整页 minimumSizeHint 被撑到
        #   1163px，**默认窗口一打开右侧就被裁掉 173px，而且没有滚动条**
        #   （页面不在 QScrollArea 里）。
        #
        #   改成分两行的 QGridLayout：首行是主操作（安装/卸载），次行是次要操作。
        #   这样最小宽度降到约 350px，窄窗口与 125% / 150% 字号下都不再溢出。
        btn_grid = QGridLayout()
        self._install_btn = QPushButton(_("安装"))
        self._install_btn.setProperty("primary", True)
        self._install_btn.clicked.connect(self._on_install)
        btn_grid.addWidget(self._install_btn, 0, 0)

        self._uninstall_btn = QPushButton(_("卸载"))
        self._uninstall_btn.clicked.connect(self._on_uninstall)
        btn_grid.addWidget(self._uninstall_btn, 0, 1)

        self._verify_btn = QPushButton(_("校验"))
        self._verify_btn.clicked.connect(self._on_verify)
        btn_grid.addWidget(self._verify_btn, 0, 2)

        self._local_install_btn = QPushButton(_("从本地目录安装…"))
        self._local_install_btn.clicked.connect(self._on_local_install)
        btn_grid.addWidget(self._local_install_btn, 1, 0)

        self._switch_source_btn = QPushButton(_("切换市场源…"))
        self._switch_source_btn.clicked.connect(self._on_switch_source)
        btn_grid.addWidget(self._switch_source_btn, 1, 1)

        self._enable_btn = QPushButton(_("启用到当前项目"))
        self._enable_btn.clicked.connect(self._on_enable)
        btn_grid.addWidget(self._enable_btn, 2, 0)

        self._disable_btn = QPushButton(_("在当前项目禁用"))
        self._disable_btn.clicked.connect(self._on_disable)
        btn_grid.addWidget(self._disable_btn, 2, 1)
        btn_grid.setColumnStretch(2, 1)
        detail_layout.addLayout(btn_grid)

        splitter.addWidget(detail_panel)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter, 1)

        # ── 底部状态 ──
        self._footer = QLabel("")
        self._footer.setObjectName("mutedLabel")
        self._footer.setWordWrap(True)
        root.addWidget(self._footer)

        self._set_offline_state(_("尚未加载。点击「刷新」从插件目录拉取（需联网）。"))

    # ── 样式 ───────────────────────────────────────────────────
    def _toggle_technical(self, checked: bool) -> None:
        """展开/收起技术细节区（默认收起；永不折叠项不在此区）。"""
        self._detail_technical.setVisible(checked)
        self._tech_toggle.setText(_("隐藏技术细节") if checked else _("显示技术细节"))

    def _apply_style(self, *_args: Any) -> None:
        t = ThemeManager.instance().tokens
        self.setStyleSheet(f"""
            QLabel#tagLabel {{
                color: {t.primary};
            }}
            QLabel#capabilityLabel {{
                color: {t.text};
                padding: 8px 10px;
                border: 1px solid {t.border};
                border-left: 3px solid {t.primary};
                border-radius: {RADIUS["md"]}px;
                background: {t.nav};
            }}
            QListWidget {{
                border: 1px solid {t.border};
                border-radius: {RADIUS["md"]}px;
                padding: 6px;
                background: {t.surface};
                alternate-background-color: {t.canvas};
            }}
            QListWidget::item {{
                padding: 8px 10px;
                margin: 1px 0;
                border-radius: {RADIUS["sm"]}px;
                border-left: 3px solid transparent;
            }}
            QListWidget::item:hover {{
                background: {t.nav};
            }}
            QListWidget::item:selected {{
                background: {t.selection};
                color: {t.primary};
                border-left: 3px solid {t.primary};
                font-weight: 600;
            }}
            QTextEdit {{
                border: 1px solid {t.border};
                border-radius: {RADIUS["md"]}px;
                padding: 10px;
                background: {t.surface};
                font-family: {FONT_FAMILY_MONO};
                font-size: {scaled_font_px("small")}px;
            }}
        """)

    # ── 生命周期 ──────────────────────────────────────────────

    # ── 拉取目录 ──────────────────────────────────────────────


    # ── 列表与详情 ────────────────────────────────────────────


    # ── 安装 / 卸载 / 校验 ────────────────────────────────────


    # ── 辅助 ───────────────────────────────────────────────────


