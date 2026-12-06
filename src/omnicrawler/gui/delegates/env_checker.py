"""Environment detection, first-launch guidance, and quick experience."""
from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtWidgets import QCheckBox, QFileDialog, QGridLayout, QInputDialog, QMessageBox

from ..i18n import _
from ..navigation import NavIndex
from ..widgets.toast import ToastManager
from ._base import _BaseDelegate

logger = logging.getLogger(__name__)

#: I2 的复选框 objectName。测试按它找控件 —— 欢迎弹窗上**本来就有一个** QCheckBox
#: （"不再显示"），只按类型找会拿到错的那个。
SHORTCUT_CHECKBOX_NAME = "create_desktop_shortcut_checkbox"


def offline_demo_available() -> bool:
    """离线演示（services.offline_demo.create_demo_workspace）当前是否可用。

    实测（用 sys.meta_path 屏蔽模块后真跑）：缺 reportlab 或 pypdfium2 时
    create_demo_workspace 直接抛 ImportError，而 main._create_offline_demo 里
    那次调用**在 try 之外** —— 用户点「5 分钟演示」看到的是崩溃而不是提示。
    两者分别在 pdf-write / pdf extra 里，源码安装常缺，
    因此按钮按此判据**不出现**。
    """
    import importlib.util

    return all(
        importlib.util.find_spec(name) is not None
        for name in ("reportlab", "pypdfium2")
    )


class EnvironmentChecker(_BaseDelegate):
    """Environment detection, first-launch guidance, and quick experience."""

    # ── S3.1.1：后台任务结果应用（主线程回调）────────────────────────

    def _apply_probe_result(self, available: bool, version: str) -> None:
        mw = self._mw
        mw._omnicrawler_available = available
        if available:
            mw._settings.omnicrawler_version = version
            mw._settings.env_checked = True
            ToastManager.instance().success(_("环境就绪: {0}").format(version))
        else:
            QMessageBox.warning(
                mw, _("环境检测"),
                _("仍无法启动内置引擎，请重新解压完整便携包或检查安全软件拦截。"),
            )

    def _apply_install_result(self, ok: bool, result: str) -> None:
        mw = self._mw
        from ...core.runtime_paths import resolve_cli_command

        if ok:
            mw._omnicrawler_available = True
            mw._omnicrawler_path = resolve_cli_command("omnicrawler")
            mw._settings.omnicrawler_path = mw._omnicrawler_path
            mw._task_runner.set_omnicrawler_path(mw._omnicrawler_path)
            ToastManager.instance().success(_("安装成功！"))
        else:
            QMessageBox.warning(mw, _("安装失败"), result)

    def ensure_data_mode_choice(self) -> None:
        mw = self._mw
        from ...core.runtime_paths import application_dir, configure_data_mode, is_frozen
        if not is_frozen():
            return
        app_root = application_dir()
        if any((app_root / name).is_file() for name in ("PORTABLE.flag", "portable.flag", "data-mode.json")):
            return
        choices = [_('完全便携：数据放在程序目录'), _('本机数据：程序便携，数据放在本机'), _('自选数据目录')]
        selected, accepted = QInputDialog.getItem(
            mw, _("首次启动：选择数据位置"),
            _("以后可在设置中修改；迁移时可复制整个工作区。"), choices, 0, False,
        )
        if not accepted:
            selected = choices[0]
        try:
            if selected == choices[1]:
                configure_data_mode("local")
            elif selected == choices[2]:
                directory = QFileDialog.getExistingDirectory(mw, _("选择工作区根目录"), str(app_root))
                if not directory:
                    # S3.1.11：取消选择目录后不静默回退 portable——
                    # 保留当前数据模式并提示，用户明确选择不被静默丢弃
                    ToastManager.instance().warning(_("已取消自定义数据目录选择；数据位置保持不变。"))
                    return
                configure_data_mode("custom", directory)
            else:
                configure_data_mode("portable")
            # F53：数据模式变更会改变 portable_data_root() 结果；
            # 重置设置单例，让 settings.ini 落在新数据根，避免本会话配置写错目录。
            from ..settings import AppSettings

            AppSettings.reset()
            AppSettings.instance()
        except OSError as exc:
            QMessageBox.warning(mw, _("数据位置未保存"), str(exc))

    def check_environment(self, silent: bool = True) -> bool:
        mw = self._mw
        from ...core.runtime_paths import bundled_browser_available
        from ..runner.env_checker import check_omnicrawler
        available, version = check_omnicrawler(mw._omnicrawler_path)
        mw._omnicrawler_available = available
        if available:
            mw._settings.omnicrawler_version = version
            mw._settings.env_checked = True
            if not silent:
                browser_status = _("，内置 Chromium 已就绪") if bundled_browser_available() else ""
                ToastManager.instance().info(_("环境就绪: {0}{1}").format(version, browser_status))
            return True
        return False

    def recheck_env(self) -> None:
        mw = self._mw
        self.check_environment(silent=False)
        if not mw._omnicrawler_available:
            QMessageBox.warning(mw, _("环境检测"), _("omnicrawler 命令不可用。请确保 OmniCrawler 框架已安装。"))

    def switch_project(self) -> None:
        mw = self._mw
        if mw._task_runner.is_running:
            ToastManager.instance().warning(_("当前任务运行期间无法切换工作区目录。"))
            return
        directory = QFileDialog.getExistingDirectory(mw, _("选择 OmniCrawler 项目根目录"), str(mw._project_root))
        if directory:
            mw._project_root = Path(directory)
            mw._settings.project_root = str(mw._project_root)
            # S3.1.27：重建依赖项目根的组件（task_runner/autosave/history/template_loader），
            # 不再只改标签
            mw._rebuild_project_components()
            self.update_project_label()
            ToastManager.instance().info(_("项目目录已切换"))

    def update_project_label(self) -> None:
        mw = self._mw
        path_str = str(mw._project_root)
        if len(path_str) > 60:
            path_str = "..." + path_str[-57:]
        mw._project_label.setText(_("📁 ") + path_str)

    def on_first_launch(self) -> None:
        mw = self._mw
        self.check_environment(silent=True)
        if not mw._omnicrawler_available:
            self.show_env_setup_dialog()
        mw._autosave.scan_and_emit()
        if mw._settings.is_first_launch and not mw._settings.has_run_history:
            mw._settings.is_first_launch = False
            self.show_welcome_dialog()

    def show_welcome_dialog(self) -> None:
        mw = self._mw
        mw._nav.setCurrentRow(NavIndex.HOME)
        mw._task_canvas.restart()
        mw._task_canvas.focus_url_input()
        msg = QMessageBox(mw)
        msg.setWindowTitle(_("欢迎使用 OmniCrawler"))
        msg.setIcon(QMessageBox.Icon.Information)
        msg.setText(_("OmniCrawler 可以从网站提取结构化数据。\n\n")
            + _("  · 静态网页：在工作台输入网址即可\n")
            + _("  · 动态页面：浏览器模式自动渲染\n")
            + _("  · 数据接口：直接调用 API 并认证\n")
            + _("  · PDF 文档：自动下载并 OCR 识别\n\n")
            + _("选择开始使用的方式："))
        # ★ B1-2①：原「1. 向导模式」按钮**没有任何 clickedButton 分支**，而它还是
        #   **默认按钮** —— 全新用户回车 = 什么都没发生（五步向导已退役，见
        #   gui/wizard/__init__.py）。删掉它，默认按钮改成一个真动作。
        start_btn = msg.addButton(_("1. 开始使用"), QMessageBox.ButtonRole.AcceptRole)
        # 离线演示要 reportlab + pypdfium2（实测缺任一即 ImportError，且
        # main._create_offline_demo 的调用在 try 之外）。不满足就**不给按钮** ——
        # 与本文件 _add_shortcut_checkbox 同一判据：控件不出现，而不是"出现但点了没用"。
        demo_btn = (
            msg.addButton(_("2. 5 分钟演示"), QMessageBox.ButtonRole.ActionRole)
            if offline_demo_available()
            else None
        )
        tmpl_btn = msg.addButton(_("3. 浏览模板"), QMessageBox.ButtonRole.ActionRole)
        msg.setDefaultButton(start_btn)
        # Establish Qt ownership before setCheckBox: on PySide6 a parentless
        # local wrapper can otherwise disappear while QMessageBox retains it.
        cb = QCheckBox(_("不再显示"), msg)
        cb.setChecked(False)
        msg.setCheckBox(cb)
        shortcut_cb = self._add_shortcut_checkbox(msg)
        msg.exec()
        clicked = msg.clickedButton()
        # I2：只有**用户勾了**才建；取消 / 直接关掉（clickedButton 为 None）都不建。
        if shortcut_cb is not None and shortcut_cb.isChecked() and clicked is not None:
            self.create_desktop_shortcut()
        if clicked == start_btn:
            # 模态框关掉后焦点可能已丢；显式交回网址输入框，让"开始使用"落在可操作处。
            mw._task_canvas.focus_url_input()
        elif demo_btn is not None and clicked == demo_btn:
            mw._start_demo()
        elif clicked == tmpl_btn:
            mw._open_template_browser()

    def _add_shortcut_checkbox(self, msg: QMessageBox) -> QCheckBox | None:
        """I2：把"创建桌面快捷方式"挂到**既有**欢迎弹窗上（**默认不勾**）。

        不新增弹窗、不新增流程：欢迎弹窗本身就是"只问一次"的载体
        （`is_first_launch` 已在 `on_first_launch()` 里消费）。
        非 Windows ⇒ 返回 None，控件**不出现**（不是"出现但点了没用"）。
        """
        from ...core.win_shortcut import is_platform_supported

        if not is_platform_supported():
            return None
        checkbox = QCheckBox(_("在桌面创建快捷方式"), msg)
        checkbox.setObjectName(SHORTCUT_CHECKBOX_NAME)
        checkbox.setChecked(False)
        # QMessageBox 只有一个 setCheckBox 槽位（被"不再显示"占了）⇒ 第二个复选框
        # 只能加进它内部的 QGridLayout；放在最后一行、横跨所有列。
        layout = msg.layout()
        if isinstance(layout, QGridLayout):
            layout.addWidget(checkbox, layout.rowCount(), 0, 1, layout.columnCount())
        else:  # pragma: no cover - Qt 的 QMessageBox 内部始终是 QGridLayout
            logger.warning(_("欢迎弹窗布局不是 QGridLayout，跳过快捷方式复选框"))
            return None
        return checkbox

    def create_desktop_shortcut(self) -> None:
        """I2：创建桌面 / 开始菜单快捷方式（欢迎弹窗勾选与设置菜单共用这一条路径）。

        失败**不重试、不静默**：给 Toast + 日志。整体包一层 ``except Exception`` ——
        一个可选功能绝不允许拖垮主流程。真正的正确性由 **CI 的读回断言**保证
        （ctypes 误用是 AV 崩溃而非 Python 异常，这里的兜底管不了那种情形）。
        """
        from ...core import win_shortcut

        try:
            result = win_shortcut.create_shortcut_for_app()
        except Exception:  # noqa: BLE001 - 可选功能，任何失败都不该冒泡到 UI 线程
            logger.exception(_("创建桌面快捷方式时发生异常"))
            ToastManager.instance().warning(_("创建快捷方式失败，详见日志。"))
            return
        if result.ok:
            ToastManager.instance().success(_("已在桌面创建快捷方式。"))
        else:
            logger.warning(_("未创建快捷方式：%s"), result.detail)
            ToastManager.instance().warning(_("未能创建快捷方式：{0}").format(result.detail))

    def show_env_setup_dialog(self) -> None:
        mw = self._mw
        from ...core.runtime_paths import bundled_cli_path, is_frozen
        from ..runner.env_checker import check_omnicrawler, try_auto_install

        if is_frozen():
            # F33/F34：便携版没有 pip，也不该引导自动安装；
            # 未就绪多为冷启动慢或被杀软拦截，主按钮改为"重试检测"
            bundled = bundled_cli_path()
            path_hint = str(bundled) if bundled else _("（未找到内置 CLI）")
            msg = QMessageBox(mw)
            msg.setWindowTitle(_("环境配置"))
            msg.setText(_("内置引擎暂未就绪。\n已探测到: {0}\n\n"
                          + _("可能原因：首次冷启动较慢或被杀毒软件拦截。\n")
                          + _("请点击「重试检测」；若持续失败请重新解压完整便携包。")).format(path_hint))
            retry_btn = msg.addButton(_("重试检测"), QMessageBox.ButtonRole.AcceptRole)
            # 便携包自包含：不提供"手动指定路径"/"自动安装"（外部 CLI 无配套 worker 且无 pip）
            msg.addButton(_("跳过（仅编辑配置）"), QMessageBox.ButtonRole.RejectRole)
            msg.exec()
            clicked = msg.clickedButton()
            if clicked == retry_btn:
                # S3.1.1：探测移入后台线程，界面不再冻结（冷启动可能 60s）
                from ..core.background_worker import BackgroundWorker, run_worker

                class _ProbeWorker(BackgroundWorker):
                    def work(self) -> tuple[bool, str]:
                        return check_omnicrawler(mw._omnicrawler_path)

                run_worker(
                    _ProbeWorker(),
                    on_succeeded=lambda payload: self._apply_probe_result(*payload),
                )
            return

        msg = QMessageBox(mw)
        msg.setWindowTitle(_("环境配置"))
        msg.setText(_("未检测到 omnicrawler 命令。请选择配置方式："))
        auto_btn = msg.addButton(_("自动安装"), QMessageBox.ButtonRole.ActionRole)
        manual_btn = msg.addButton(_("手动指定路径"), QMessageBox.ButtonRole.ActionRole)
        msg.addButton(_("跳过（仅编辑配置）"), QMessageBox.ButtonRole.RejectRole)
        msg.exec()
        clicked = msg.clickedButton()
        if clicked == auto_btn:
            # S3.1.1：pip 安装移入后台线程，安装期间界面可交互
            from ..core.background_worker import BackgroundWorker, run_worker

            class _InstallWorker(BackgroundWorker):
                def work(self) -> tuple[bool, str]:
                    return try_auto_install(mw._project_root)

            run_worker(
                _InstallWorker(),
                on_succeeded=lambda payload: self._apply_install_result(*payload),
            )
        elif clicked == manual_btn:
            filepath, _filter = QFileDialog.getOpenFileName(mw, _("选择 omnicrawler 可执行文件"),
                filter=_("可执行文件 (*.exe *.bat *.cmd);;所有文件 (*)"))
            if filepath:
                available, version = check_omnicrawler(filepath)
                if available:
                    mw._omnicrawler_available = True
                    mw._omnicrawler_path = filepath
                    mw._settings.omnicrawler_path = filepath
                    mw._settings.omnicrawler_version = version
                    mw._task_runner.set_omnicrawler_path(filepath)
                    ToastManager.instance().success(_("环境就绪"))
                else:
                    QMessageBox.warning(mw, _("无效路径"), _("指定的路径无效"))

    def quick_experience(self) -> None:
        mw = self._mw
        if mw._config.fields or mw._config.seed_urls:
            reply = QMessageBox.question(mw, _("快速体验"), _("当前配置将被覆盖，是否继续？"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                return
        # ★ B1-2③：原实现把种子钉在 https://www.example.com/news —— 实测 **404**，
        #   且直接调 run_task() **绕过试跑闸**（闸门原先只在 main._request_run 里）。
        #   种子改用离线入门任务（services.getting_started.create_starter）：
        #   source.kind=file、零网络、不依赖 PDF 栈（实测屏蔽 reportlab/pypdfium2 仍可生成）。
        #   试跑闸本身已下沉到唯一运行出口 run_controller.run_task()，这里照常调 run_task()。
        from ...services.getting_started import create_starter

        try:
            config_path = create_starter(mw._project_root / "demos" / "getting-started")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(mw, _("快速体验"), _("无法生成离线示例任务：{0}").format(exc))
            return
        from ..core.config_serializer import load_yaml

        config = load_yaml(config_path)
        mw._config = config
        mw._config_path = config_path
        mw._config_label.setText(str(config_path))
        mw._refresh_canvas()
        ToastManager.instance().info(_("离线示例任务已加载，先试跑再点 ▶ 运行"))
        reply = QMessageBox.question(mw, _("快速体验"), _("离线示例任务已加载！是否立即运行此任务？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.Yes:
            # 不绕过闸门：未试跑时 run_task() 会提示「试跑已失效」并**不启动 worker**。
            mw._run_delegate.run_task()
