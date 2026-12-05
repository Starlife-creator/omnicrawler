"""OmniCrawler GUI 工作台 — 主入口。

启动 Application 主窗口。本入口**始终**需要 PySide6；
无 GUI 的任务执行请直接用 CLI：``omnicrawler run -c <配置>``
（该入口不依赖 PySide6，可用于 CI/CD 与 SSH 会话）。

架构说明：MainWindow 是组合根，通过 delegate 类分发功能（菜单 / 工具栏 / 主题 /
错误对话框 / 环境检查 / 帮助 / 运行控制 / 配置 / 登录会话 / 中央区域装配）。
每个 delegate 持有主窗口的**弱引用**，并显式写作 ``self._mw.X`` 访问它——
历史上的 ``__getattr__`` 透明转发已删除（FINAL 长期债 #1 Phase B）。
"""

from __future__ import annotations

import argparse
import copy
import logging
import sys
import traceback
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Any

import yaml

from .._version import __version__ as APP_VERSION  # noqa: N812

# 冷启动提速：低频功能（AI 设置/插件管理/运行对比）的重型依赖在
# 使用点函数内懒导入（ai_env≈70ms/plugin_inspector≈53ms/run_compare≈26ms）
from ..core.config import load_config as load_core_config
from ..core.logging_utils import configure_logging
from ..core.runtime_paths import (
    application_dir,
    configure_runtime_environment,
    is_frozen,
    package_resource,
    portable_data_root,
    resolve_cli_command,
)
from ..pipeline_ops.preflight import run_preflight
from ..services.application_service import ApplicationService
from ..services.config_history import ConfigHistory
from ..services.controllers import ResultController, RunController, TaskController
from ..services.natural_language_task import NaturalLanguageDraft
from ..services.offline_demo import create_demo_workspace
from ..services.ux_service import QuickTaskDraft
from . import shutdown_coordinator
from .app_icon import app_icon
from .core.autosave import AutosaveManager
from .core.config_model import CrawlConfig
from .core.config_serializer import load_yaml, to_yaml
from .core.template_loader import TemplateLoader
from .core.workers import (
    ActionRecorderWorker,
    SampleRunWorker,
    SiteInspectionWorker,
)
from .delegates import (
    CentralAreaBuilder,
    EnvironmentChecker,
    ErrorDialogHelper,
    HelpDialogManager,
    LoginSessionDelegate,
    MenuBuilder,
    ThemeManager,
    ToolbarManager,
    WindowChromeBuilder,
    navigation_host,
)
from .delegates import (
    ConfigManager as ConfigDelegate,
)
from .delegates import (
    RunController as RunDelegate,
)
from .design_system import VisualTokens
from .i18n import _
from .navigation import (
    NavIndex,  # noqa: F401  # S3.1.2 re-export
    NavKey,
)
from .runner.env_checker import (
    find_project_root,
)
from .runner.worker_task_runner import WorkerTaskRunner as TaskRunner
from .settings import AppSettings, apply_saved_gui_language
from .shortcuts import GlobalShortcutManager
from .theme_bridge import install_theme_apply_handler
from .views.task_history import TaskHistory
from .widgets.resource_monitor import ResourceMonitor
from .widgets.toast import ToastManager

LOGGER = logging.getLogger(__name__)


_GUI_APP_HOLD = None


try:
    from PySide6.QtCore import (
        QProcess,
        QThread,
        QTimer,
        QUrl,
        Slot,
    )
    from PySide6.QtGui import (
        QAction,
        QCloseEvent,
        QDesktopServices,
        QDragEnterEvent,
        QDropEvent,
    )
    from PySide6.QtWidgets import (
        QApplication,
        QComboBox,
        QDialog,
        QInputDialog,
        QLabel,
        QMainWindow,
        QMenu,
        QMessageBox,
        QPushButton,
        QStatusBar,
        QSystemTrayIcon,
        QWidget,
    )
except ImportError as e:
    print(_(f"PySide6 未安装，无法启动图形界面: {e}"), file=sys.stderr)
    print(_("请运行: pip install omnicrawler-platform[gui]"), file=sys.stderr)
    sys.exit(1)
GUI_VERSION = APP_VERSION


class MainWindow(QMainWindow):
    """OmniCrawler GUI 主窗口 — 组合根，通过 delegate 分发功能。"""

    # ---- 类级类型声明（由 delegate.setup() 在 __init__ 中创建） ----
    _recent_menu: QMenu
    _schedule_action: QAction
    _run_btn: QPushButton
    _stop_btn: QPushButton
    _pause_btn: QPushButton
    _toggle_btn: QPushButton
    _resource_label: QLabel
    _resource_profile_combo: QComboBox
    _mode_combo: QComboBox
    _visual_tokens: VisualTokens
    _omnicrawler_available: bool
    _omnicrawler_path: str
    _project_root: Path
    _dnd_mode: bool
    _statusbar: QStatusBar
    _tray_icon: QSystemTrayIcon | None
    # ---- 由 WindowChromeBuilder 装配的窗口外壳部件（批次 6-4d） ----
    # 与中央区域同理：主窗口只按名字持有、跨面板共享，不碰类型细节。
    _project_label: QLabel
    _config_label: QLabel
    _status_indicator: Any
    _status_text: QLabel
    _dnd_label: QLabel
    _finish_label: QLabel
    _help_center: Any
    # ---- 由 CentralAreaBuilder.setup() 装配的中央区域控件 ----
    # 批次 6-4b 把 226 行装配搬进 delegates/central_area.py 之后，本类不再 import
    # 那些 view/widget 类型（否则又把耦合搬回来）。这里的 Any 是**有意**的：
    # 主窗口只按名字持有它们、只做跨面板协调，不碰它们的类型细节。
    _nav: Any
    _nav_pages: dict[int, int]
    #: 导航项 key → 行号 / 行号 → key（条目 6：导航按能力过滤后行号是运行期算的）
    _nav_row_by_key: dict[str, int]
    _nav_key_by_row: dict[int, str]
    _stack: Any
    _workspace_widget: Any
    _advanced_summary: Any
    _task_canvas: Any
    _yaml_editor: Any
    _monitor_status: Any
    _monitor_status_text: Any
    _elapsed_label: Any
    _progress_bar: Any
    _progress_url_label: Any
    _result_table: Any
    _file_list: Any
    _chart_view: Any
    _home: Any
    _evidence_view: Any
    _pdf_workbench: Any
    _convert_tool: Any
    _change_monitor: Any
    _plugin_market: Any
    _developer_inspector: Any
    _scene_panel: Any
    _login_session_view: Any
    _qml_showcase: Any
    # 委托/后台构建的方法内赋值属性（方法内局部 import 类型，注解延迟求值）
    _log_console: Any
    _page_transition: Any
    # `_running_task_id` 在 __init__ 里**真初始化**：状态回调可能先于首次运行到达它
    # （CI 实测：macOS 上任务极快结束时触发 `AttributeError`）
    _running_task_id: str | None
    _preflight_pending: bool

    def __init__(self) -> None:
        global _GUI_APP_HOLD
        _GUI_APP_HOLD = QApplication.instance()
        super().__init__()
        self._init_window_frame()
        self._init_core_state()
        self._init_project_context()
        self._init_runtime_state()
        self._init_ui_and_signals()

    def _init_window_frame(self) -> None:
        """窗口外壳：对象名、初始运行状态、标题与尺寸。"""
        self.setObjectName("omnicrawlerMainWindow")
        self.setAccessibleName(_("OmniCrawler 工作台主窗口"))
        # 先置空：运行状态回调可能在任何一次 `run` 之前抵达（见类注解处的 CI 实测说明）
        self._running_task_id = None
        self.setWindowTitle(_("OmniCrawler GUI 工作台 v{0}").format(GUI_VERSION))
        self.setMinimumSize(860, 520)
        self.resize(1180, 760)

        # ---- 插件信任询问器（本地创作者签名未入信任列表时弹窗确认） ----
        from ..plugins.plugins import (
            TrustPromptResult,
            set_default_trust_prompter,
        )

        def _gui_trust_prompter(
            plugin_id: str, username: str, fingerprint: str
        ) -> TrustPromptResult:
            from PySide6.QtWidgets import QMessageBox

            box = QMessageBox(self)
            box.setWindowTitle(_("信任确认"))
            box.setText(
                _("插件 {0} 的作者 {1}（公钥指纹 {2}）不在本地信任列表。\n\n信任后该作者后续发布的插件将自动加载。").format(
                    plugin_id, username, fingerprint
                )
            )
            trust_button = box.addButton(
                _("信任并加载"), QMessageBox.ButtonRole.AcceptRole
            )
            once_button = box.addButton(
                _("仅本次加载"), QMessageBox.ButtonRole.AcceptRole
            )
            reject_button = box.addButton(
                _("拒绝"), QMessageBox.ButtonRole.RejectRole
            )
            box.setDefaultButton(reject_button)
            box.exec()
            clicked = box.clickedButton()
            if clicked is trust_button:
                return TrustPromptResult.TRUST_AND_LOAD
            if clicked is once_button:
                return TrustPromptResult.LOAD_ONCE
            return TrustPromptResult.REJECT

        set_default_trust_prompter(_gui_trust_prompter)

    def _init_core_state(self) -> None:
        """核心状态：设置/配置/控制器/去抖定时器，以及各 delegate 的构造。"""
        # ---- 核心状态 ----
        self._settings = AppSettings.instance()
        self._config = CrawlConfig()
        self._config_path: Path | None = None
        self._update_check_worker: Any = None
        # 执行更新的后台线程（与检查分开持有：检查可重入、执行必须互斥）
        self._update_apply_worker: Any = None
        self._task_controller: TaskController | None = None
        self._run_controller: RunController | None = None
        self._result_controller: ResultController | None = None
        self._updating_editor = False
        self._updating_workspace = False
        # 画布→编辑器同步的去抖定时器（§A-11：单个可重启，不随每次编辑新建）
        self._workspace_sync_timer = QTimer(self)
        self._workspace_sync_timer.setSingleShot(True)
        self._workspace_sync_timer.setInterval(300)
        self._workspace_sync_timer.timeout.connect(self._sync_workspace_to_editor)
        self._dnd_mode = self._settings.dnd_enabled

        # ---- 创建 delegates ----
        self._menu_builder = MenuBuilder(self)
        self._toolbar_manager = ToolbarManager(self)
        self._theme_manager = ThemeManager(self)
        install_theme_apply_handler(self)  # theme.apply 的宿主端（见 gui/theme_bridge.py）
        self._error_helper = ErrorDialogHelper(self)
        self._env_checker = EnvironmentChecker(self)
        self._help_dialogs = HelpDialogManager(self)
        self._run_delegate = RunDelegate(self)
        self._config_delegate = ConfigDelegate(self)
        self._login_session = LoginSessionDelegate(self)
        self._central_area = CentralAreaBuilder(self)
        self._chrome = WindowChromeBuilder(self)

    def _init_project_context(self) -> None:
        """项目上下文：项目根目录、CLI 路径探测、依赖项目根的核心组件。"""
        # ---- 项目根目录 ----
        project_root_str = self._settings.project_root
        if project_root_str and Path(project_root_str).is_dir():
            self._project_root = Path(project_root_str)
        else:
            # S4.2 ⑤：兜底不再用 cwd（随启动位置漂移）——冻结用数据根，
            # 源码环境用应用目录（稳定，不指向随意的启动目录）
            found = portable_data_root() if is_frozen() else find_project_root()
            fallback = portable_data_root() if is_frozen() else application_dir()
            self._project_root = found or fallback
            self._settings.project_root = str(self._project_root)
        self._config_history = ConfigHistory(self._project_root / ".config_history")

        # ---- 环境检测 ----
        self._omnicrawler_path = resolve_cli_command(self._settings.omnicrawler_path)
        if self._omnicrawler_path != self._settings.omnicrawler_path:
            self._settings.omnicrawler_path = self._omnicrawler_path
        self._omnicrawler_available = False

        # ---- 核心组件（S3.1.27：抽方法，切换项目可重建）----
        self._build_project_components()

    def _init_runtime_state(self) -> None:
        """运行期状态容器（任务计时、后台作业列表、插件注册表等）。"""
        # ---- 运行状态 ----
        self._task_start_time: datetime | None = None
        self._task_elapsed_timer: QTimer | None = None
        self._inspection_jobs: list[SiteInspectionWorker] = []
        self._sample_jobs: list[SampleRunWorker] = []
        self._probe_jobs: list[SiteInspectionWorker] = []
        self._recorder_worker: ActionRecorderWorker | None = None
        # P2：意图区 URL 探活共享抓取器（懒创建，关闭时释放）
        self._probe_fetcher: Any | None = None
        self._close_after_background_jobs = False
        self._plugin_registry: Any | None = None
        self._builtin_background_controller: Any | None = None

    def _init_ui_and_signals(self) -> None:
        """构建界面（菜单/工具栏/状态栏/中央区域/托盘）并连接全局信号。"""
        # ---- 构建 UI ----
        self._theme_manager.refresh_accessibility()
        self._env_checker.ensure_data_mode_choice()
        # F53：数据模式弹窗可能重置设置单例（settings.ini 换目录），重新绑定当前实例
        self._settings = AppSettings.instance()
        self._menu_builder.setup()
        self._toolbar_manager.setup()
        self._chrome.setup_status_bar()
        self._central_area.setup()
        self._chrome.restore_workspace_background()
        self._chrome.setup_help_center()
        self._theme_manager.apply_ui_mode(self._settings.ui_mode)
        self._chrome.setup_system_tray()
        self._install_plugin_ui()

        # ---- 连接信号 ----
        self._setup_global_shortcuts()
        ToastManager.instance().bind(self)
        QTimer.singleShot(100, self._on_first_launch)  # 复合方法（含画布/身份欢迎），保留

    def _maybe_show_identity_welcome(self) -> None:
        """首启检查：无本地身份时引导创建（插件生态签名身份）。"""
        try:
            from .views.identity_welcome import maybe_show_identity_welcome

            maybe_show_identity_welcome(self)
        except Exception:  # noqa: BLE001 - 引导失败不影响使用
            pass

    def _builtin_background(self) -> Any:
        """Lazily create the plugin-independent host visual surface."""

        if self._builtin_background_controller is None:
            from types import SimpleNamespace

            from .background_host import BackgroundController

            self._builtin_background_controller = BackgroundController(
                self,
                SimpleNamespace(
                    background_id="builtin.workspace",
                    label=_("工作台背景"),
                    default_opacity=1.0,
                    default_dim=0.15,
                ),
            )
        return self._builtin_background_controller

    def _select_workspace_background(self) -> None:
        """Choose a host-rendered local background without installing a plugin."""

        from PySide6.QtWidgets import QFileDialog

        selected, _filter = QFileDialog.getOpenFileName(
            self,
            _("选择工作台背景"),
            self._settings.workspace_background_path,
            _("背景媒体 (*.png *.jpg *.jpeg *.webp *.gif *.bmp *.mp4 *.webm *.mov *.mkv)"),
        )
        if not selected:
            return
        try:
            self._builtin_background().set_media(selected)
            self._settings.workspace_background_path = selected
            ToastManager.instance().success(_("工作台背景已启用"))
        except (OSError, ValueError) as exc:
            ToastManager.instance().error(_(f"无法启用工作台背景：{exc}"))

    def _clear_workspace_background(self) -> None:
        controller = self._builtin_background_controller
        if controller is not None:
            controller.disable()
        self._settings.workspace_background_path = ""
        ToastManager.instance().info(_("工作台背景已清除"))

    def _show_workspace_background_settings(self) -> None:
        self._chrome.show_workspace_background_settings()

    # --- ErrorDialogHelper ---
    def _show_error_dialog(
        self, exc: BaseException, context: str = "", *, retry_callback: Callable[[], None] | None = None,
        traceback_obj: TracebackType | None = None
    ) -> None:
        self._error_helper.show_error_dialog(
            exc, context, retry_callback=retry_callback, traceback_obj=traceback_obj
        )

    # --- EnvironmentChecker ---
    def _on_first_launch(self) -> None:
        self._env_checker.on_first_launch()
        self._maybe_show_identity_welcome()
        self._maybe_show_canvas_welcome_tip()

    def _maybe_show_canvas_welcome_tip(self) -> None:
        """P3：首启只讲 1 点（PRD §3.1）——无任何历史任务时画布气泡提示。"""
        if self._has_saved_tasks():
            return
        self._task_canvas.maybe_show_welcome_tip()

    def _has_saved_tasks(self) -> bool:
        """是否有已保存任务（配置历史目录存在非空快照）。无法判断时保守不打扰。"""
        try:
            root = self._config_history.root
            return root.exists() and any(root.rglob("*.yaml"))
        except Exception:  # noqa: BLE001
            return True

    # ================================================================
    #  UI 构建
    # ================================================================

    def _market_app_config(self) -> Any:
        """市场视图使用的 AppConfig：与插件运行时同源，失败则回退内置默认。

        复用 ``_plugin_app_config()``（它已把当前 GUI 项目状态转成 AppConfig），
        使市场的 ``plugins.catalog_url`` / ``http.proxy`` / ``egress.*`` 与任务抓取、
        插件运行时保持一致（#74 §4）；配置不可用时不能让市场面板打不开。
        """
        try:
            return self._plugin_app_config()
        except Exception as exc:  # noqa: BLE001 - 降级到内置默认，市场面板仍可用
            LOGGER.warning(_("构建市场配置失败，回退到内置默认: %s"), exc)
            return None

    def _plugin_app_config(self) -> Any:
        """Build the plugin runtime config from the current GUI project state."""

        return self._gui_app_config(plugin_fail_open=True)

    def _login_app_config(self) -> Any:
        """登录会话页使用的 AppConfig —— 与任务运行期同源（session / http / source 段）。

        与市场面板同一条转换路子（``CrawlConfig`` → YAML → ``deep_merge(DEFAULTS)``），
        但不改 ``plugins`` 段：登录会话与插件运行时无关。
        """
        return self._gui_app_config()

    def _gui_app_config(self, *, plugin_fail_open: bool | None = None) -> Any:
        """把当前 GUI 项目状态转成引擎侧 ``AppConfig``（唯一转换点）。

        ``plugin_fail_open=True`` 时把 ``plugins.fail_open`` 置真（插件运行时的既有
        语义）；``None`` 表示不动该段。
        """

        from ..core.config import DEFAULTS, AppConfig, deep_merge

        serialized = yaml.safe_load(to_yaml(self._config)) or {}
        if not isinstance(serialized, dict):
            raise ValueError(_("当前项目配置无法转换为运行配置"))
        raw = deep_merge(copy.deepcopy(DEFAULTS), serialized)
        if plugin_fail_open is not None:
            plugins = raw.setdefault("plugins", {})
            if not isinstance(plugins, dict):
                raise ValueError(_("当前项目的 plugins 配置段必须是对象"))
            # GUI isolates a broken plugin without relaxing signature, permission, or
            # sandbox gates. Other approved plugins and the workbench remain usable.
            plugins["fail_open"] = plugin_fail_open
        root = self._project_root.resolve()
        workspace = Path(self._config.workspace).expanduser()
        if not workspace.is_absolute():
            workspace = (root / workspace).resolve()
        path = self._config_path or (root / ".omnicrawler-gui.yaml")
        return AppConfig(path, root, raw, workspace)

    def _clear_plugin_ui(self) -> None:
        from .plugin_host import clear_plugin_ui

        clear_plugin_ui(self)
        registry = getattr(self, "_plugin_registry", None)
        self._plugin_registry = None
        if registry is not None:
            try:
                registry.close()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(_("关闭 GUI 插件运行资源失败: %s"), exc)

    def _install_plugin_ui(self, *, notify: bool = False) -> bool:
        """Reload plugin UI from the active project config and expose failures."""

        from ..pipeline import build_registry
        from ..plugins.plugins import Registry
        from .plugin_host import install_plugin_ui as _install_plugin_ui

        self._clear_plugin_ui()
        registry = Registry()
        load_errors: list[str] = []
        try:
            registry = build_registry(self._plugin_app_config())
        except Exception as exc:  # noqa: BLE001 - 插件问题不阻塞 GUI 启动
            LOGGER.warning("GUI startup plugin load failed: %s", exc)
            load_errors.append(_(f"插件运行配置加载失败：{exc}"))
        from .plugin_host import plugin_error_lines

        load_errors.extend(plugin_error_lines(registry.plugin_errors))
        try:
            load_errors.extend(_install_plugin_ui(self, registry))
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("Plugin UI install failed: %s", exc)
            load_errors.append(_(f"插件界面装配失败：{exc}"))
        self._plugin_registry = registry
        self._plugin_ui_errors = load_errors
        if load_errors:
            LOGGER.warning("GUI plugin reload completed with errors: %s", "; ".join(load_errors))
            if notify:
                ToastManager.instance().error(
                    _("插件配置已保存，但有 {0} 个插件未能加载：{1}").format(
                        len(load_errors), load_errors[0]
                    )
                )
            return False
        return True

    def _build_project_components(self) -> None:
        """S3.1.27：构建/重建依赖项目根的组件（switch_project 时复用）。"""
        self._config_history = ConfigHistory(self._project_root / ".config_history")
        self._task_runner = TaskRunner(
            omnicrawler_path=self._omnicrawler_path,
            project_root=self._project_root,
        )
        self._task_runner.log_line.connect(self._run_delegate.on_log_line)
        self._task_runner.progress.connect(self._run_delegate.on_progress)
        self._task_runner.state_changed.connect(self._run_delegate.on_task_state_changed)
        self._task_runner.task_finished.connect(self._run_delegate.on_task_finished)

        self._autosave = AutosaveManager(self._project_root)
        self._autosave.draft_found.connect(self._on_draft_found)
        self._autosave.save_failed.connect(
            lambda msg: ToastManager.instance().warning(msg)
        )

        self._template_loader = TemplateLoader(
            builtin_dir=package_resource("omnicrawler", "templates"),
            user_dir=self._project_root / "templates",
            additional_builtin_dirs=(package_resource("omnicrawler", "gui", "templates"),),
            additional_user_dirs=(self._project_root / "templates_installed",),  # G4：市场安装模板可被发现
        )
        self._task_history = TaskHistory(
            self._project_root,
            max_entries=self._settings.history_max_entries,
            max_days=self._settings.history_max_days,
        )
        self._task_history.load_config_requested.connect(self._load_history_config)
        self._task_history.view_results_requested.connect(self._load_history_results)
        self._resource_monitor = ResourceMonitor(project_root=self._project_root)

    def _rebuild_project_components(self) -> None:
        """S3.1.27：切换项目后重建依赖项目根的组件（不再只改标签）。"""
        # FINAL-G1：必须先捕获旧引用再重建。原实现先 _build_project_components()
        # 让 self._autosave/_task_history 指向新对象，再对这些"新"对象 deleteLater：
        # 新 TaskHistory 在下轮事件循环被销毁（后续调用抛 Internal C++ object
        # already deleted），旧 AutosaveManager/TaskRunner 则整体泄漏。
        old_autosave = self._autosave
        old_task_history = self._task_history
        self._build_project_components()
        for widget in (old_autosave, old_task_history):
            if isinstance(widget, QWidget):
                widget.deleteLater()

    def _check_for_updates(self) -> None:
        self._chrome.check_for_updates()

    def _restart_application(self) -> None:
        """拉起同一个可执行文件再退出当前进程。

        ★ 只在**冻结包**下提供：源码模式下"重启"会变成用解释器重跑当前脚本，
        行为与用户预期不符（`sys.executable` 是 python 而不是应用）。
        ★ 落地后旧二进制已被改名让位、新的在原路径上，所以再启动同一个路径就是新版。
        """
        from ..core.runtime_paths import is_frozen

        if not is_frozen():
            ToastManager.instance().info(_("开发环境下请手动重启；更新已写入磁盘"))
            return
        try:
            started, _pid = QProcess.startDetached(sys.executable, sys.argv[1:])
        except Exception as exc:  # noqa: BLE001 - 重启失败不该影响"更新已完成"这个事实
            LOGGER.debug("restart failed: %s", exc, exc_info=True)
            started = False
        if not started:
            ToastManager.instance().warning(_("重启失败，请手动关闭并重新打开应用"))
            return
        self._quit_application()

    def _quit_application(self) -> None:
        """走**正常关闭路径**退出（closeEvent 里的安全收尾：停任务、清恢复草稿、
        释放连接池），而不是直接 QApplication.quit() —— 后者会跳过那些收尾。
        """
        self.close()

    # ================================================================
    #  信号连接
    # ================================================================

    def _setup_global_shortcuts(self) -> None:
        self._shortcut_manager = GlobalShortcutManager(self)
        self._shortcut_manager.register_all({
            "save": self._config_delegate.save_config,
            "run": self._request_run,
            "stop": self._run_delegate.stop_task,
            "toggle_editor": self._toggle_workspace_editor,
            "open_templates": self._show_template_library,
            "refresh": self._refresh_results_page,
            "format_yaml": self._format_yaml_from_shortcut,
            "toggle_dnd": lambda: self._theme_manager.toggle_dnd(not self._dnd_mode),
        })

    # ================================================================
    #  导航与页面切换
    # ================================================================

    def _refresh_results_page(self) -> None:
        if self._result_controller is not None:
            self._result_controller.query()
        # 走公开的 current_path，不再跨对象读私有 `_filepath`（§A-34）
        if hasattr(self, "_result_table") and self._result_table.current_path:
            self._result_table.refresh()
        if hasattr(self, "_chart_view") and self._chart_view.current_path:
            self._chart_view.load_csv(self._chart_view.current_path)
        ToastManager.instance().success(_("结果页已刷新"))

    def _format_yaml_from_shortcut(self) -> None:
        if self._stack.currentIndex() == 1:
            self._yaml_editor._format_yaml()
        else:
            ToastManager.instance().warning(_("请先切换到 YAML 编辑器"))

    def _open_pdf_workbench(self, request: str) -> None:
        """从首页跳到 PDF 工作台，并带上自然语言需求（§A-27）。

        **插件未安装时 `_pdf_workbench` 是 None**（`central_area` 按可用性条件
        构造视图），此时不能直接调它的方法——实测会抛
        `AttributeError: 'NoneType' object has no attribute 'set_pending_request'`。
        改为给用户一条可操作提示，并引导去 OmniCrawler 市场。
        """
        if self._pdf_workbench is None:
            from ..services import document_facade

            reason = document_facade.document_capability()["reason"]
            # 非阻塞 Toast（QMessageBox 是模态框，无头环境没人点确定
            # ⇒ 永久卡住；CI 三平台曾因此各卡 90 分钟被 cancelled）。
            from .widgets.toast import ToastManager

            ToastManager.instance().info(f"{reason}\n" + _("可在「OmniCrawler 市场」中安装后使用。"))
            navigation_host.goto_nav(self, NavKey.PLUGIN_MARKET)
            return
        navigation_host.goto_nav(self, NavKey.PDF_WORKBENCH)
        self._pdf_workbench.set_pending_request(request)

    def _on_nav_changed(self, index: int) -> None:
        # 条目 6 第二步：页面切换与各页预加载按 key 分派，实现见
        # delegates/navigation_host（main.py 受 C-#19 只降不升门禁约束）。
        navigation_host.on_nav_changed(
            self, index, toggle_text=(_("⇄ 工作台"), _("⇄ 编辑器"))
        )

    def _apply_quick_task(self, draft: QuickTaskDraft) -> None:
        self._apply_task_draft(draft)
        self._refresh_canvas()
        navigation_host.goto_nav(self, NavKey.WORKSPACE)
        self._set_status(_("快速草案已生成：请查看自动决定和修改入口，然后先试跑"))

    def _apply_natural_task(self, draft: NaturalLanguageDraft) -> None:
        """Preserve the user's words and extracted topics when entering the wizard."""
        self._apply_task_draft(draft.task)
        self._config.task_description = draft.request
        if draft.topics:
            self._config.topic_include_any = list(dict.fromkeys(topic for topic in draft.topics if topic.strip()))
        self._refresh_canvas()
        navigation_host.goto_nav(self, NavKey.WORKSPACE)
        cadence = {"weekly": _("每周"), "daily": _("每天"), "monthly": _("每月"), "manual": _("手动")}
        self._set_status(_("已从自然语言生成草案；建议频率：{0}。请确认工作台内容并先试跑。").format(
            cadence.get(draft.schedule, draft.schedule)
        ))

    def _on_record_selected_for_review(self, record: dict) -> None:
        """从结果表格跳转到证据查看器。"""
        workspace = Path(self._config.workspace).expanduser()
        self._evidence_view.set_workspace(workspace if workspace.is_absolute() else self._project_root / workspace)
        self._evidence_view.show_record(record)
        navigation_host.goto_nav(self, NavKey.EVIDENCE)  # 导航到证据查看器

    def _apply_task_draft(self, draft: QuickTaskDraft) -> None:
        self._config.seed_urls = [draft.url]
        self._config.task_intent = draft.intent
        self._config.source_kind = draft.source_kind
        self._config.max_pages = draft.max_pages
        self._config.download.enabled = draft.download_files
        if draft.download_files and ".pdf" not in self._config.download.extensions:
            self._config.download.extensions.append(".pdf")
        self._config.process_pdf = draft.process_pdf
        self._config.monitor_same_url = draft.monitor_changes
        self._config.incremental = draft.monitor_changes
        self._config.output_formats = list(draft.output_formats)
        goal = self._config.passthrough.setdefault("task", {})
        goal.update(requested_fields=list(draft.fields), multi_value_fields=list(draft.multi_value_fields),
                    goal_warnings=list(draft.warnings), unsupported=list(draft.unsupported))

    def _show_getting_started(self) -> None:
        from .views.task_tools import open_task_tools

        open_task_tools(self, initial_action="onboarding")

    def _create_starter(self) -> None:
        from ..services.getting_started import create_starter

        try:
            path = create_starter(self._project_root / "demos" / "getting-started")
            self._config = load_yaml(path)
            self._config_path = path
            self._config_label.setText(str(path))
            self._refresh_canvas()
            navigation_host.goto_nav(self, NavKey.WORKSPACE)
            self._set_status(_("离线入门任务已创建：先查看字段并试跑，通过后运行，再到结果页核对导出。"))
        except (OSError, ValueError) as exc:
            self._error_helper.show_error_dialog(exc, _("创建入门任务"))

    def _create_offline_demo(self) -> None:
        # ★ B1-2① 附带修：create_demo_workspace 硬依赖 reportlab + pypdfium2（实测屏蔽后
        #   ImportError），而这次调用原先**在 try 之外** —— 未装 pdf-write/pdf extra 时
        #   点「5 分钟演示」得到的是未捕获异常而不是提示。
        try:
            demo = create_demo_workspace(self._project_root / "demos" / "offline-onboarding")
        except ImportError as exc:
            QMessageBox.warning(
                self, _("离线演示不可用"),
                _("生成演示文件需要 PDF 组件（reportlab / pypdfium2），当前未安装。\n\n"
                  "可改用首页「离线入门任务」，或在「OmniCrawler 市场」安装文档组件后重试。\n\n"
                  "详情：{0}").format(exc),
            )
            return
        try:
            self._config = load_yaml(demo.config)
            self._config_path = demo.config
            self._config_label.setText(str(demo.config))
            self._refresh_canvas()
            navigation_host.goto_nav(self, NavKey.WORKSPACE)
            self._set_status(_("离线演示已准备：无需网络，可直接查看并试跑"))
        except (OSError, ValueError) as exc:
            self._error_helper.show_error_dialog(exc, _("创建离线演示"))

    def _toggle_workspace_editor(self) -> None:
        """在工作台与 YAML 编辑器之间切换。

        ★ 修 §A-24：原实现直接改页面栈（`_stack.setCurrentIndex`），侧栏选中态不会跟着走
        ——用户看到的是「停在『任务工作台』但内容是 YAML 编辑器」。改为走导航
        （`_nav.setCurrentRow`），由 `_on_nav_changed` 统一负责页面切换与编辑器回填。
        """
        # 条目 6 第二步：按 key 判断当前页，不再比较静态行号。
        current_key = self._nav_key_by_row.get(self._nav.currentRow())
        navigation_host.goto_nav(
            self,
            NavKey.WORKSPACE if current_key == NavKey.YAML_EDITOR else NavKey.YAML_EDITOR,
        )

    def _bind_application_controllers(self) -> None:
        # U3：配置保存/重载后让登录会话页重新取一次配置（含 userspace/session 段改动）
        self._login_session.invalidate()
        self._plugin_market.set_app_config(self._market_app_config())
        if self._config_path is None:
            self._task_controller = self._run_controller = self._result_controller = None
            return
        service = ApplicationService(self._config_path)
        self._task_controller = TaskController(service)
        self._run_controller = RunController(service)
        self._result_controller = ResultController(service)
        session_file = Path(service.load()["config"]["workspace"]) / "worker-session.json"
        if session_file.is_file() and not self._task_runner.is_running:
            self._task_runner.attach(session_file)

    # ================================================================
    #  任务工作台/YAML 编辑器同步
    # ================================================================

    def _on_workspace_changed(self) -> None:
        """画布变更 → 延迟同步到 YAML 编辑器（300ms 去抖）。

        ★ 修 §A-11：原实现把 `_updating_editor` 在同一函数里置真又立刻置假，
        标志形同虚设；同时每次触发都 `QTimer.singleShot` 新建一个 300ms 定时器，
        连续编辑会堆积多个。现在改用**单个可重启的定时器**做去抖，标志只在
        「真正在写编辑器」的那一小段里为真（那才是它要挡的回声）。
        """
        self._workspace_sync_timer.start()

    def _sync_workspace_to_editor(self) -> None:
        self._updating_editor = True
        try:
            self._yaml_editor.update_from_config(self._config)
        finally:
            self._updating_editor = False

    def _on_editor_sync_to_form(self, config: CrawlConfig) -> None:
        if self._updating_workspace:
            return
        self._updating_workspace = True
        self._config = config
        # P0：外部（YAML 编辑器）编辑 → 画布外部编辑检测（无冲突静默同步，有冲突锁定二选一）
        self._task_canvas.notify_external_edit(config)
        self._updating_workspace = False

    # ================================================================
    #  运行前检查与小样本试跑
    # ================================================================

    def _request_trial_run(self) -> None:
        """画布「先试跑 N 页」：先持久化配置，再用画布设定的页数试跑。"""
        self._config_delegate.save_config()
        if not self._config_path:
            return
        self._start_sample_run(self._task_canvas.trial_pages())

    def _request_run(self) -> None:
        """工作台「开始全量运行」：保存配置后交给 run_delegate.run_task()。

        ★ 试跑一致性闸不在这里（B1-2③）：已下沉到唯一运行出口
        RunController.run_task() —— 本方法只是三个调用点之一，
        闸门留在这一处等于另外两条路都能绕过。
        """
        self._config_delegate.save_config()
        if not self._config_path:
            return
        self._run_delegate.run_task()

    def _open_yaml_view(self) -> None:
        """画布「查看 YAML」：切到侧栏 YAML 编辑器页并载入当前配置。"""
        self._yaml_editor.update_from_config(self._config)
        navigation_host.goto_nav(self, NavKey.YAML_EDITOR)

    def _show_preflight(self) -> None:
        if not self._config_path:
            self._config_delegate.save_config_as()
        if not self._config_path:
            return
        self._config_delegate.save_config()
        # S3.1.1：预检移入后台线程，避免冻结界面
        from .core.background_worker import BackgroundWorker, run_worker

        config_path = self._config_path

        class _PreflightWorker(BackgroundWorker):
            def __init__(self, path: str, parent: QWidget | None = None) -> None:
                super().__init__(parent)
                self._config_path = path

            def work(self) -> dict:
                return run_preflight(load_core_config(self._config_path))

        self._preflight_pending = True
        run_worker(
            _PreflightWorker(str(config_path)),
            on_succeeded=self._apply_preflight,
            on_failed=self._on_preflight_failed,
        )

    def _show_dependency_center(self) -> None:
        """功能设置页的「环境与依赖」面板（决策四 P1：只读徽标 + 就地安装入口）。

        打开即检测（后台探测，不冻结 UI），缺失项由**用户主动点击**才安装——
        不自动装、不弹框（决策四 A）。非模态显示，便于用户对照主界面操作。
        """
        from .views.dependency_center import open_dependency_center

        registry = None
        try:
            from ..sources.mirror_registry import MirrorRegistry

            candidate = MirrorRegistry(self._config)
            registry = candidate if candidate.enabled else None
        except Exception as exc:  # noqa: BLE001 - 镜像不可用不影响官方源安装
            import logging

            logging.getLogger(__name__).warning(_("镜像注册表不可用：%s"), exc)
        self._dependency_center = open_dependency_center(
            self,
            registry=registry,
            config_raw=self._dependency_config_raw(),
            persist_patch=self._persist_dependency_config_patch,
        )

    def _dependency_config_raw(self) -> dict:
        """当前配置的原始字典（供「环境与依赖」面板判断镜像是否已启用）。"""
        import yaml

        from .core.config_serializer import to_yaml

        try:
            return yaml.safe_load(to_yaml(self._config)) or {}
        except Exception as exc:  # noqa: BLE001 - 读不出按"未启用镜像"处理
            import logging

            logging.getLogger(__name__).warning(_("读取配置失败：%s"), exc)
            return {}

    def _persist_dependency_config_patch(self, patch: dict) -> None:
        """把依赖安装相关补丁（如"启用镜像"）合入配置并落盘。

        未打开过配置路径时静默跳过（补丁仍会在本轮内用于镜像重试）。
        """
        for key, value in (patch or {}).items():
            self._config.passthrough[key] = value
        if not self._config_path:
            return
        from .core.config_serializer import save_yaml

        save_yaml(self._config, self._config_path)

    def _on_preflight_failed(self, error: str) -> None:
        QMessageBox.warning(self, _("运行前检查失败"), error)
        self._preflight_pending = False

    def _apply_preflight(self, report: dict) -> None:
        self._preflight_pending = False
        lines = []
        icons = {"ok": "✓", "warning": "!", "error": "×"}
        for check in report["checks"]:
            lines.append(f"{icons.get(check['status'], '·')} {check['title']}：{check['message']}")
        estimate = report["estimate"]
        lines.extend([
            "",
            _(f"资源模式：{estimate['resource_profile']['name']}"),
            _(f"预计最低运行时间：{estimate['estimated_minimum_seconds']} 秒"),
            _(f"预计原始数据空间：约 {estimate['estimated_raw_storage_mb']} MB"),
        ])
        box = QMessageBox(self)
        box.setWindowTitle(_("运行前检查"))
        box.setIcon(QMessageBox.Icon.Information if report["ok"] else QMessageBox.Icon.Warning)
        box.setText(_("检查通过，可以先用 3 页小样本验证。") if report["ok"] else _("检查发现阻止运行的问题。"))
        box.setDetailedText("\n".join(lines))
        sample_button = box.addButton(_("试跑 3 页"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(_("关闭"), QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() == sample_button and report["ok"]:
            self._start_sample_run()

    def _start_sample_run(self, pages: int | None = None) -> None:
        self._run_delegate.start_sample_run(pages)

    def _finish_sample_job(self, worker: SampleRunWorker) -> None:
        self._sample_jobs = [job for job in self._sample_jobs if job is not worker]
        self._finish_deferred_close_if_safe()

    # ================================================================
    #  对话框
    # ================================================================

    def _open_error_center(self) -> None:
        workspace = Path(self._config.workspace).expanduser()
        if not workspace.is_absolute():
            workspace = self._project_root / workspace
        path = workspace / "output" / "error_center.html"
        if path.is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))
        else:
            ToastManager.instance().info(_("当前项目还没有错误中心报告；完成一次任务后会自动生成。"))

    def _show_run_comparison(self) -> None:
        # FINAL-①A：流程下沉至 views.project_dialogs（原内联 40 行）
        from .views.project_dialogs import show_run_comparison

        show_run_comparison(
            self, project_root=self._project_root,
            config_workspace=str(self._config.workspace),
        )

    def _manage_plugins(self) -> None:
        # FINAL-①A：清单 UI 下沉至 PluginManagerDialog；权限批准与配置
        # 持久化属于主窗口职责，保留在此。
        from ..plugins.plugin_inspector import inspect_directory
        from .views.project_dialogs import PluginManagerDialog

        directory = self._project_root / "plugins"
        directory.mkdir(parents=True, exist_ok=True)
        inspections = inspect_directory(directory)
        configured = self._config.passthrough.get("plugins", {})
        current_paths = configured.get("paths", []) if isinstance(configured, dict) else []
        current_resolved = {
            str((self._project_root / str(path)).resolve()) if not Path(str(path)).is_absolute() else str(Path(str(path)).resolve())
            for path in current_paths
        }
        dialog = PluginManagerDialog(
            self, project_root=self._project_root,
            current_paths=current_resolved, inspections=inspections,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected, requested_permissions = dialog.collect_selection()
        selected_grants = dialog.collect_permission_grants()
        if requested_permissions:
            answer = QMessageBox.question(
                self, _("批准插件权限"),
                _("所选插件请求以下权限：\n\n") + "\n".join(sorted(requested_permissions)) + _("\n\n是否批准？"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        plugins = self._config.passthrough.setdefault("plugins", {})
        if isinstance(plugins, dict):
            managed_paths = list(selected)
            if isinstance(plugins.get("enabled_market_plugins"), list):
                managed_paths.append("plugins_installed/")
            plugins["paths"] = list(dict.fromkeys(managed_paths))
            existing_grants = plugins.get("permission_grants", {})
            merged_grants = dict(existing_grants) if isinstance(existing_grants, dict) else {}
            # 本对话框管理项目 plugins/ 下的本地插件；保留其他来源插件的授权。
            for inspection in inspections:
                merged_grants.pop(inspection.name, None)
            merged_grants.update(selected_grants)
            plugins["permission_grants"] = merged_grants
            plugins.pop("approved_permissions", None)
        ToastManager.instance().info(_("已启用 {0} 个插件；运行前仍会执行兼容性和权限检查").format(len(selected)))

    def _configured_market_plugin_ids(self) -> set[str]:
        plugins = self._config.passthrough.get("plugins", {})
        configured = plugins.get("enabled_market_plugins") if isinstance(plugins, dict) else None
        if isinstance(configured, list):
            return {str(item) for item in configured}
        # 旧配置没有白名单时保持“已安装即启用”的历史语义，直到首次市场变更。
        market = getattr(self, "_plugin_market", None)
        return set(market._installed_ids()) if market is not None else set()  # noqa: SLF001

    def _plugin_application_service(self) -> Any:
        """Build the Qt-free service for the current market view."""
        from ..services.plugin_application import PluginApplicationService

        return PluginApplicationService(
            self._plugin_market.installed_root,
            self._plugin_market.trust_source,
        )

    def _replace_plugin_config(self, updated: dict[str, Any]) -> None:
        """Apply a service result while preserving the existing config mapping."""
        current = self._config.passthrough.get("plugins")
        if isinstance(current, dict):
            current.clear()
            current.update(updated)
        else:
            self._config.passthrough["plugins"] = updated

    def _on_market_plugin_installed(self, plugin_id: str) -> None:
        """首次市场变更建立显式白名单，新下载插件默认不启用。"""
        plugins = self._config.passthrough.get("plugins")
        if plugins is not None and not isinstance(plugins, dict):
            return
        from ..services.plugin_application import PluginApplicationService

        updated = PluginApplicationService.mark_installed_plugin(
            plugins,
            plugin_id,
            installed_ids=self._plugin_market._installed_ids(),  # noqa: SLF001
        )
        self._replace_plugin_config(updated)
        self._commit_plugin_config_change()
        self._plugin_market.set_enabled_plugins(set(updated["enabled_market_plugins"]))

    def _activate_market_plugin(self, plugin_id: str) -> None:
        from ..services.plugin_application import PluginApplicationError

        service = self._plugin_application_service()
        try:
            preview = service.preview_activation(plugin_id)
        except PluginApplicationError as exc:
            ToastManager.instance().error(_("启用失败：{0}").format(exc))
            return
        if preview.permissions:
            answer = QMessageBox.question(
                self,
                _("批准插件级权限"),
                _(
                    "即将为插件 {0} 绑定以下授权：\n\n版本：{1}\n载荷：{2}\n作者：{3}\n权限：\n{4}\n\n"
                    "插件更新、载荷变化或作者变化后，此授权会自动失效。确认启用？"
                ).format(
                    preview.name,
                    preview.version,
                    preview.artifact_sha256,
                    preview.creator_fingerprint or _("未声明"),
                    "\n".join(f"- {item}" for item in preview.permissions),
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            confirmed = service.authorize_activation(preview)
            plugins = self._config.passthrough.get("plugins")
            updated = service.enable_project_plugin(
                plugins,
                confirmed,
                default_enabled=self._configured_market_plugin_ids(),
            )
        except PluginApplicationError as exc:
            ToastManager.instance().error(_("启用失败：{0}").format(exc))
            return
        enabled = set(updated["enabled_market_plugins"])
        self._replace_plugin_config(updated)
        self._commit_plugin_config_change()
        self._plugin_market.set_enabled_plugins(enabled)
        if self._install_plugin_ui(notify=True):
            ToastManager.instance().success(
                _("已为当前项目启用并加载插件：{0}").format(plugin_id)
            )

    def _on_market_plugin_uninstalled(self, plugin_id: str) -> None:
        plugins = self._config.passthrough.get("plugins")
        if plugins is not None and not isinstance(plugins, dict):
            return
        from ..services.plugin_application import PluginApplicationService

        updated = PluginApplicationService.disable_project_plugin(
            plugins,
            plugin_id,
            default_enabled=self._configured_market_plugin_ids(),
        )
        self._replace_plugin_config(updated)
        self._commit_plugin_config_change()
        self._plugin_market.set_enabled_plugins(set(updated["enabled_market_plugins"]))
        self._install_plugin_ui(notify=True)

    def _deactivate_market_plugin(self, plugin_id: str) -> None:
        """Disable one installed market plugin for this project only."""

        enabled = self._configured_market_plugin_ids()
        if plugin_id not in enabled:
            ToastManager.instance().info(_("插件已经在当前项目禁用：{0}").format(plugin_id))
            return
        answer = QMessageBox.question(
            self,
            _("在当前项目禁用插件"),
            _(
                "将立即停止在当前项目加载插件 {0}，并撤销这个项目授予它的权限。\n\n"
                "插件文件会继续保留，其他项目不受影响；以后重新启用时需要再次确认权限。"
                "\n\n确认禁用？"
            ).format(plugin_id),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        plugins = self._config.passthrough.get("plugins")
        if plugins is not None and not isinstance(plugins, dict):
            ToastManager.instance().error(_("插件配置段结构异常，无法禁用"))
            return
        from ..services.plugin_application import PluginApplicationService

        updated = PluginApplicationService.disable_project_plugin(
            plugins,
            plugin_id,
            default_enabled=enabled,
        )
        self._replace_plugin_config(updated)
        self._commit_plugin_config_change()
        self._plugin_market.set_enabled_plugins(set(updated["enabled_market_plugins"]))
        if self._install_plugin_ui(notify=True):
            ToastManager.instance().success(
                _("已在当前项目禁用插件并撤销授权：{0}").format(plugin_id)
            )

    def _commit_plugin_config_change(self) -> None:
        """同步编辑器并持久化；无正式配置路径时至少写入崩溃恢复草稿。"""
        self._sync_workspace_to_editor()
        self._autosave.set_config(self._config)
        self._autosave.save_now()
        if self._config_path is not None:
            self._config_delegate.save_config()
        else:
            self._config_label.setText(_("未保存（插件配置已写入草稿）"))

    def _record_browser_actions(self, initial_url: object = None) -> None:
        default_url = str(initial_url) if isinstance(initial_url, str) else (
            self._config.seed_urls[0] if self._config.seed_urls else "https://"
        )
        if isinstance(initial_url, str):
            url, accepted = default_url, True
        else:
            url, accepted = QInputDialog.getText(
                self, _("学习网页操作"),
                _("填写浏览器地址栏中的入口。打开后请正常搜索、点击下一页或滚动；完成时关闭窗口："),
                text=default_url,
            )
        if not accepted or not url.strip():
            return
        output = self._project_root / "work" / "action_recordings" / f"{self._config.task_id}.yaml"
        output.parent.mkdir(parents=True, exist_ok=True)
        self._recorder_worker = ActionRecorderWorker(url.strip(), output, parent=self)

        def completed(result: dict) -> None:
            if self._close_after_background_jobs:
                return
            browser = self._config.passthrough.setdefault("browser", {})
            if isinstance(browser, dict):
                browser["actions"] = result.get("actions", [])
                browser["headless"] = True
            self._config.source_kind = "browser"
            if url.strip() not in self._config.seed_urls:
                self._config.seed_urls.insert(0, url.strip())
            self._refresh_canvas()
            ToastManager.instance().success(_("网页操作已写入当前任务；密码值已替换为 secret:// 引用"))
            QMessageBox.information(
                self, _("录制完成"),
                _(f"已记录 {len(result.get('actions', []))} 个操作并写入当前配置。\n") +

                _("密码不会明文保存，请在运行前配置 browser_password 密钥。"),
            )

        def failed(message: str) -> None:
            if self._close_after_background_jobs:
                return
            QMessageBox.warning(self, _("录制失败"), message)

        self._recorder_worker.succeeded.connect(completed)
        self._recorder_worker.failed.connect(failed)
        self._recorder_worker.finished.connect(self._recorder_worker.deleteLater)
        self._recorder_worker.finished.connect(self._finish_recorder_job)
        self._recorder_worker.start()
        ToastManager.instance().info(_("正在录制网页操作；完成后关闭录制浏览器窗口"))

    def _finish_recorder_job(self) -> None:
        self._recorder_worker = None
        self._finish_deferred_close_if_safe()

    def _manage_schedules(self) -> None:
        # FINAL-①A：CRUD UI 下沉至 ScheduleManagerDialog；"保存当前配置"
        # 经回调交回主窗口（配置对象归主窗口所有）。
        from .views.project_dialogs import ScheduleManagerDialog

        def _resolve_current_config() -> Path | None:
            if not self._config_path:
                self._config_delegate.save_config_as()
            if not self._config_path:
                return None
            self._config_delegate.save_config()
            return self._config_path

        dialog = ScheduleManagerDialog(
            self,
            database=self._project_root / "work" / "schedules.sqlite3",
            resolve_current_config=_resolve_current_config,
        )
        dialog.exec()

    def _show_template_library(self) -> None:
        self._config_delegate.show_template_library()

    # ================================================================
    #  站点智能识别
    # ================================================================

    def _inspect_site(self, url: str) -> None:
        self._config_delegate.inspect_site(url)

    # ================================================================
    #  P2：意图区 URL 探活（画布徽标，失败静默降级）
    # ================================================================

    def _probe_site(self, url: str) -> None:
        """收到画布探活请求：复用共享 AsyncFetcher（走 EgressBroker 审计）发起探测。"""
        if self._close_after_background_jobs or not url:
            return
        if self._probe_fetcher is None:
            try:
                self._probe_fetcher = self._build_probe_fetcher()
            except Exception as exc:  # noqa: BLE001
                # 探活是增强功能：创建失败静默降级，绝不阻断主流程
                self._task_canvas.set_probe_failed(url, str(exc))
                return
        worker = SiteInspectionWorker(
            url, self._config.task_intent,
            robots_fail_closed=bool(
                (self._config.passthrough.get("http") or {}).get("robots_fail_closed", True)
            ),
            fetcher=self._probe_fetcher,
            parent=self)
        worker.succeeded.connect(lambda payload: self._on_probe_finished(payload[1], payload[0]))
        worker.failed.connect(lambda message, target=url: self._on_probe_failed(target, message))
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(lambda: self._finish_probe_job(worker))
        self._probe_jobs.append(worker)
        worker.start()

    def _build_probe_fetcher(self) -> Any:
        """构建探活专用 AsyncFetcher：独立审计链，不污染任务配置。"""
        from ..core.config import DEFAULTS, AppConfig, deep_merge
        from ..fetching.async_fetcher import HTTPXAsyncFetcher

        raw = deep_merge(copy.deepcopy(DEFAULTS), {
            "project": {"name": "gui_url_probe", "workspace": "work/site_inspection"},
            "source": {"kind": "static_html", "seeds": []},
            "http": {
                "timeout_seconds": 20.0,
                "retries": 1,
                "max_response_bytes": 10_000_000,
                "respect_robots": True,
                "robots_fail_closed": True,
            },
        })
        root = self._project_root.resolve()
        config = AppConfig(root / ".omnicrawler-inspector.yaml", root, raw, root / "work" / "site_inspection")
        return HTTPXAsyncFetcher(config)

    def _on_probe_finished(self, url: str, report: dict) -> None:
        if self._close_after_background_jobs:
            return
        self._task_canvas.set_probe_result(url, report)

    def _on_probe_failed(self, url: str, message: str) -> None:
        if self._close_after_background_jobs:
            return
        # 静默降级：仅画布徽标提示，不弹窗、不改配置
        self._task_canvas.set_probe_failed(url, message)

    def _finish_probe_job(self, worker: SiteInspectionWorker) -> None:
        self._probe_jobs = [job for job in self._probe_jobs if job is not worker]
        self._finish_deferred_close_if_safe()

    def _release_probe_fetcher(self) -> None:
        """关闭探活共享抓取器（窗口退出前释放连接池与事件循环）。"""
        if self._probe_fetcher is None:
            return
        try:
            self._probe_fetcher.close()
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning("关闭探活抓取器失败: %s", exc)  # noqa
        self._probe_fetcher = None

    # ================================================================
    #  历史记录
    # ================================================================

    def _load_history_config(self, config_path: str) -> None:
        try:
            self._config = load_yaml(Path(config_path))
            self._config_path = Path(config_path)
            self._config_label.setText(self._config_path.name)
            self._refresh_canvas()
            self._install_plugin_ui(notify=True)
            navigation_host.goto_nav(self, NavKey.WORKSPACE)
            ToastManager.instance().success(_("历史配置已加载"))
        except Exception as e:
            QMessageBox.critical(self, _("加载失败"), str(e))

    def _load_history_results(self, workspace: str) -> None:
        # A14：workspace 可能含 ~ 等用户目录标记，需 expanduser 后判断绝对路径
        ws_path = Path(workspace).expanduser()
        if not ws_path.is_absolute():
            ws_path = self._project_root / ws_path
        csv_path = next(
            (path for path in (ws_path / "output" / "records.csv", ws_path / "records.csv") if path.is_file()),
            None,
        ) if ws_path.is_dir() else None
        if csv_path:
            self._result_table.load_csv(csv_path)
            self._chart_view.load_csv(csv_path)
            files = next(
                (path for path in (ws_path / "artifacts", ws_path / "downloads") if path.is_dir()),
                ws_path,
            )
            self._file_list.set_directory(files)
            navigation_host.goto_nav(self, NavKey.RESULTS)
        else:
            # ★ 修 §A-25：此前没有 else —— 缺 results.csv 时点了「查看结果」毫无反应，
            # 用户无法区分「没结果」与「按钮坏了」。
            ToastManager.instance().warning(
                _("该任务下没有找到结果文件（records.csv）：{0}").format(ws_path)
            )

    def _auto_load_results(self) -> None:
        # A14：workspace 可能含 ~ 等用户目录标记，需 expanduser 后判断绝对路径
        workspace = Path(self._config.workspace).expanduser()
        if not workspace.is_absolute():
            workspace = self._project_root / workspace
        csv_path = next(
            (path for path in (workspace / "output" / "records.csv", workspace / "records.csv") if path.is_file()),
            None,
        )
        if csv_path:
            self._result_table.load_csv(csv_path)
            self._chart_view.load_csv(csv_path)
        download_dir = (
            workspace / "artifacts"
            if (workspace / "artifacts").is_dir()
            else workspace / self._config.download.output_dir
        )
        if download_dir.is_dir():
            self._file_list.set_directory(download_dir)

    def _export_markdown(self) -> None:
        self._run_delegate.export_markdown()

    def _open_result_folder(self) -> None:
        # A14：workspace 可能含 ~ 等用户目录标记，需 expanduser 后判断绝对路径
        workspace = Path(self._config.workspace).expanduser()
        if not workspace.is_absolute():
            workspace = self._project_root / workspace
        if workspace.is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(workspace)))

    @Slot(str)
    def _on_draft_found(self, draft_path: str) -> None:
        reply = QMessageBox.question(
            self, _("恢复草稿"),
            _("检测到未保存的更改，是否恢复？\n\n草稿文件: {0}").format(draft_path),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            config = self._autosave.load_draft(Path(draft_path))
            if config:
                self._config = config
                self._config_path = None
                self._config_label.setText(_("已恢复的草稿"))
                self._refresh_canvas()
                self._install_plugin_ui(notify=True)
                ToastManager.instance().success(_("草稿已恢复"))
            else:
                # 草稿坏了或已不存在时此前**界面毫无反应**（点了「恢复」像没点过）。
                ToastManager.instance().warning(
                    _("草稿恢复失败：文件可能已被删除或内容损坏。\n草稿仍在：{0}").format(
                        draft_path
                    )
                )

    # ================================================================
    #  窗口事件
    # ================================================================

    def _background_threads(self) -> list[QThread]:
        """Return unique auxiliary threads that must finish before window teardown."""
        # worker 已是 QThread 子类（统一 BackgroundWorker 模式，长期债收敛）
        threads: list[QThread] = list(self._inspection_jobs)
        threads.extend(self._probe_jobs)
        threads.extend(self._sample_jobs)
        if self._recorder_worker is not None:
            threads.append(self._recorder_worker)
        # Views and child dialogs own additional QThread subclasses.  Include
        # every descendant so closing the main window never destroys one while
        # its ``run()`` method is still active.
        threads.extend(self.findChildren(QThread))
        return list(dict.fromkeys(threads))

    def _request_background_shutdown(self) -> None:
        """Ask auxiliary work to stop without deleting a live QThread."""
        # 变更监测先停：它的 30s 轮询若在本流程之后再起一次检查，
        # 那次检查不会被下面的等待覆盖，关闭就永远收敛不了
        monitor = getattr(self, "_change_monitor", None)
        if monitor is not None:
            monitor.shutdown()
        self._home.shutdown()
        for thread in self._background_threads():
            if thread.isRunning():
                thread.requestInterruption()
                thread.quit()

    def _finish_deferred_close_if_safe(self) -> None:
        """Close only after worker-owned QThreads have actually stopped."""
        if not self._close_after_background_jobs:
            return
        if any(thread.isRunning() for thread in self._background_threads()):
            QTimer.singleShot(100, self._finish_deferred_close_if_safe)
            return
        self._close_after_background_jobs = False
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._task_runner.is_running:
            # P2-2/1：合并为单次确认弹窗——有托盘 3 选 1，无托盘 2 选 1（无"隐藏"）
            tray_visible = bool(self._tray_icon and self._tray_icon.isVisible())
            box = QMessageBox(self)
            box.setWindowTitle(_("确认退出"))
            box.setText(_("任务正在运行中。关闭窗口将如何处理？"))
            stop_btn = box.addButton(_("停止任务并退出"), QMessageBox.ButtonRole.DestructiveRole)
            if tray_visible:
                # 有托盘才允许隐藏到后台；无托盘时提供隐藏入口会导致窗口不可恢复（P2-1）
                hide_btn = box.addButton(_("最小化到后台"), QMessageBox.ButtonRole.AcceptRole)
            box.addButton(_("取消"), QMessageBox.ButtonRole.RejectRole)
            box.exec()
            clicked = box.clickedButton()
            if tray_visible and clicked == hide_btn:
                self.hide()
                event.ignore()
                return
            if clicked != stop_btn:
                event.ignore()
                return
            self._task_runner.stop()
        if any(thread.isRunning() for thread in self._background_threads()):
            self._close_after_background_jobs = True
            self._request_background_shutdown()
            self._set_status(_("正在安全结束后台操作，完成后将自动退出"))
            QTimer.singleShot(100, self._finish_deferred_close_if_safe)
            event.ignore()
            return
        # 关闭清理序列整块下沉到 `gui/shutdown_coordinator.py`（顺序即契约）。
        shutdown_coordinator.teardown(self)
        event.accept()

    def _refresh_canvas(self) -> None:
        """外部配置/模式切换后重载任务画布。"""
        self._task_canvas.load_config(self._config)
        if hasattr(self, "_resource_profile_combo"):
            for index in range(self._resource_profile_combo.count()):
                if self._resource_profile_combo.itemData(index) == self._config.resource_profile:
                    self._resource_profile_combo.blockSignals(True)
                    self._resource_profile_combo.setCurrentIndex(index)
                    self._resource_profile_combo.blockSignals(False)
                    break
        self._theme_manager.apply_ui_mode(self._settings.ui_mode)

    def _set_status(self, text: str) -> None:
        self._statusbar.showMessage(text, 5000)
        ToastManager.instance().info(text)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            for url in event.mimeData().urls():
                if url.isLocalFile():
                    path = Path(url.toLocalFile())
                    if path.suffix.lower() in (".yaml", ".yml", ".csv", ".zip"):
                        event.acceptProposedAction()
                        return
        event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        for url in event.mimeData().urls():
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            suffix = path.suffix.lower()
            if suffix in (".yaml", ".yml"):
                try:
                    self._config = load_yaml(path)
                    self._config_path = path
                    self._config_label.setText(path.name)
                    self._refresh_canvas()
                    ToastManager.instance().success(_("配置已加载: {0}").format(path.name))
                except Exception as e:
                    QMessageBox.critical(self, _("加载失败"), str(e))
            elif suffix == ".csv":
                self._result_table.load_csv(path)
                self._chart_view.load_csv(path)
                # 走导航而不是直接改栈：否则侧栏仍停在原页面（§A-24）
                navigation_host.goto_nav(self, NavKey.RESULTS)
                ToastManager.instance().success(_("结果文件已加载: {0}").format(path.name))
            elif suffix == ".zip":
                self._config_delegate._import_from_path(path)
        event.acceptProposedAction()

    # ================================================================
    #  Delegate 引用的辅助方法
    # ================================================================

    def _start_demo(self) -> None:
        """EnvironmentChecker 引用 — 转发到离线演示。"""
        self._create_offline_demo()

    def _open_template_browser(self) -> None:
        """EnvironmentChecker 引用 — 转发到模板库。"""
        self._show_template_library()

    def _show_pdf_region_dialog(self) -> None:
        """MenuBuilder 引用 — 打开 PDF 区域选择对话框。"""
        # 迁移后（2026-11-17）：该对话框随 PDF 工作台迁入插件 document-workbench。
        # 经 facade 按需加载；插件未装时给可操作提示（不抛栈）。
        from ..services import document_facade

        document_facade.require_document("pdf.region_selector")
        document_facade.pdf_region_selector()(self).exec()

    def _open_ai_service_center(self) -> None:
        self._config_delegate.open_ai_service_center()

def _safe_int(value: Any, default: int) -> int:
    """解析整数，非数字值回退默认（避免 .env 脏数据使 AI 静默不可用）。"""
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


# ================================================================
#  入口函数
# ================================================================

def main() -> int:
    """应用主入口。

    Returns:
        退出码：0 成功，1 失败。
    """
    # S3.1.7：运行时环境配置从模块顶层迁入 main()——import gui.main 无副作用
    configure_runtime_environment()
    apply_saved_gui_language()
    parser = argparse.ArgumentParser(
        prog="omnicrawler-gui",
        description=_("OmniCrawler GUI 工作台 — 可视化爬虫配置与管理工具"),
    )
    parser.add_argument(
        "--log-level", type=str, default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help=_("日志级别（默认: INFO）"),
    )

    args = parser.parse_args()

    try:
        # ★ 2026-12-03：`privacy/redact_enabled` 这个开关之前**没有任何消费者**（实测：
        #   全仓只有它自己的 getter/setter 和两条测试）。而 `PRIVACY.md` §5 已经对用户
        #   承诺它控制「日志与错误对话框中的 URL / 凭据参数脱敏」。开关不接线 = 承诺无效。
        # ★ 读设置失败不能阻断启动（QSettings 在沙箱环境下可能拒绝读），
        #   且失败时必须回到**脱敏开启** —— 这个开关的安全侧就是 True。
        try:
            redact_query = bool(AppSettings.instance().privacy_redact_enabled)
        except Exception:  # noqa: BLE001 - 读不到设置不该让 GUI 起不来
            logging.getLogger(__name__).warning(
                _("读取隐私脱敏开关失败，按「开启」处理"), exc_info=True
            )
            redact_query = True
        configure_logging(
            args.log_level, log_format="text", redact_query=redact_query,
        )

        # 便携设置重定向不再使用 QSettings.setDefaultFormat/setPath：
        # 已证实对 QSettings(org, app) 构造在 Windows 上无效（仍落注册表）。
        # 统一由 gui/settings.make_qsettings 在 is_frozen() 下用带路径构造落
        # 应用数据根 INI（F53 同语义）。
        app = QApplication(sys.argv)
        app.setApplicationName("OmniCrawler GUI")
        app.setOrganizationName("OmniCrawler")
        app.setApplicationVersion(GUI_VERSION)
        # 品牌批次 B1：应用自身图标（窗口标题栏 / 任务栏 / Alt-Tab）。
        # desktopFileName 供 Wayland app_id 与 .desktop 文件名匹配（I1b 联动，触点 2）。
        app.setDesktopFileName("omnicrawler")
        app.setWindowIcon(app_icon())

        window = MainWindow()
        window.show()

        def _global_exception_hook(
            exc_type: type[BaseException],
            exc_value: BaseException,
            exc_tb: TracebackType | None,
        ) -> None:
            traceback.print_exception(exc_type, exc_value, exc_tb)
            if hasattr(window, '_show_error_dialog'):
                window._show_error_dialog(exc_value, traceback_obj=exc_tb)
            sys.__excepthook__(exc_type, exc_value, exc_tb)

        sys.excepthook = _global_exception_hook
        return app.exec()

    except Exception as e:
        print(_(f"严重错误: {e}"), file=sys.stderr)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
