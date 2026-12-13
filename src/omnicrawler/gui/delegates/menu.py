"""Menu bar construction delegate."""
from __future__ import annotations

from PySide6.QtGui import QAction, QActionGroup, QKeySequence
from PySide6.QtWidgets import QMenu, QMessageBox

from ..i18n import _, get_available_languages, get_current_language
from ..settings import GUI_LANGUAGE_KEY
from ._base import _BaseDelegate


class MenuBuilder(_BaseDelegate):
    """Builds and manages the main window menu bar."""

    def _edit_delivery_privacy(self) -> None:
        from secrets import token_urlsafe

        from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout

        from ...core.credentials import DELIVERY_ALIAS_SECRET, get_secret, seal_secret
        from ...quality.delivery_privacy import DEFAULT_KINDS, read_profile, write_profile

        parent = self._mw
        try:
            settings = read_profile()
        except (ValueError, OSError):
            QMessageBox.warning(parent, _("交付脱敏"), _("无法读取交付脱敏设置，请从应用数据目录检查设置文件。"))
            return
        dialog = QDialog(parent)
        dialog.setWindowTitle(_("交付脱敏"))
        form = QFormLayout(dialog)
        enabled = QCheckBox(_("新任务默认脱敏"), dialog)
        enabled.setChecked(settings.get("enabled", True))
        form.addRow(enabled)
        action = QComboBox(dialog)
        for name, label in (
            ("label", _("替换为类型标记")), ("mask", _("部分遮盖")), ("remove", _("删除敏感内容")), ("alias", _("生成项目内稳定代号")),
        ):
            action.addItem(label, name)
        action.setCurrentIndex(action.findData(settings.get("action", "label")))
        form.addRow(_("处理方式"), action)
        kinds = {}
        for kind, label in (
            ("email", _("邮箱")), ("phone", _("手机号")), ("id_card", _("证件号")),
            ("bank_card", _("银行卡号")), ("ipv4", _("IPv4 地址")), ("secret_token", _("疑似令牌")),
        ):
            option = QCheckBox(label, dialog)
            option.setChecked(kind in settings.get("kinds", DEFAULT_KINDS))
            kinds[kind] = option
            form.addRow(option)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, parent=dialog,
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            if enabled.isChecked() and action.currentData() == "alias":
                try:
                    get_secret(DELIVERY_ALIAS_SECRET)
                except ValueError:
                    seal_secret(DELIVERY_ALIAS_SECRET, token_urlsafe(32))
            write_profile({"enabled": enabled.isChecked(), "action": action.currentData(),
                           "kinds": [kind for kind, option in kinds.items() if option.isChecked()]})
        except (ValueError, OSError, RuntimeError):
            QMessageBox.warning(parent, _("交付脱敏"), _("无法保存交付脱敏设置或代号凭据。"))

    def _add_language_menu(self, settings_menu: QMenu) -> None:
        mw = self._mw
        menu = settings_menu.addMenu(_("界面语言 / Language"))
        assert menu is not None
        active = get_current_language()
        selected = mw._settings.value(GUI_LANGUAGE_KEY, active, str)
        group = QActionGroup(menu)
        labels = {"zh_CN": _("简体中文"), "en_US": "English"}

        def select_language(language: str) -> None:
            window = self._mw
            window._settings.set_value(GUI_LANGUAGE_KEY, language)
            if language != active:
                QMessageBox.information(
                    window, _("界面语言 / Language"),
                    _("界面语言将在重启后生效。 / The language will change after restart."),
                )

        for language in get_available_languages():
            action = QAction(labels.get(language, language), menu)
            action.setCheckable(True)
            action.setChecked(language == selected)
            action.triggered.connect(lambda _checked=False, code=language: select_language(code))
            group.addAction(action)
            menu.addAction(action)

    def _inspect_current_site(self) -> None:
        """菜单入口：用当前任务画布里的网址做站点智能识别。

        ★ 2026-11-29：整条识别链路（``main._inspect_site`` →
        ``config_manager.inspect_site`` → ``SiteInspectionWorker`` →
        ``on_site_inspected`` 的「套用推荐模板」对话框）**没有任何 GUI 入口** ——
        ``_inspect_site`` 零调用方。用户只能在 CLI 用
        ``omnicrawler templates inspect <URL>`` 拿到同样的信息。

        放在 delegate 而不是 MainWindow：主窗口有行数/方法数预算
        （`check_main_window_size` 会判红），而这段逻辑与菜单职责同层。

        没有网址时给出**可操作的**提示 —— 「点了没反应」会让用户以为功能坏了。
        """
        from PySide6.QtWidgets import QMessageBox

        mw = self._mw
        url = ""
        canvas = getattr(mw, "_task_canvas", None)
        edit = getattr(canvas, "_url_edit", None) if canvas is not None else None
        if edit is not None:
            url = str(edit.text()).strip()
        if not url:
            QMessageBox.information(
                mw,
                _("智能识别站点"),
                _("请先在任务画布的网址框里填入一个完整网址（含 https:// ）。"),
            )
            return
        mw._inspect_site(url)

    def _add_sample_templates(self, task_menu: QMenu) -> None:
        templates = task_menu.addMenu(_("复制试跑模板（不含路径）"))
        assert templates is not None
        for label, use_sdk in (("CLI", False), ("Python SDK", True)):
            action = templates.addAction(label)
            assert action is not None
            action.triggered.connect(
                lambda _checked=False, sdk=use_sdk: self._mw._config_delegate.copy_sample_template(sdk=sdk)
            )

    def setup(self) -> None:
        """Set up the menu bar with all menus and actions."""
        mw = self._mw
        menubar = mw.menuBar()
        assert menubar is not None

        # File menu
        file_menu = menubar.addMenu(_("文件(&F)"))
        assert file_menu is not None
        new_action = QAction(_("新建任务(&N)"), mw)
        new_action.triggered.connect(mw._config_delegate.new_config)
        file_menu.addAction(new_action)

        open_action = QAction(_("打开任务(&O)..."), mw)
        open_action.setShortcut(QKeySequence.StandardKey.Open)
        open_action.triggered.connect(mw._config_delegate.open_config)
        file_menu.addAction(open_action)

        file_menu.addSeparator()
        mw._recent_menu = QMenu(_("最近文件"), mw)
        file_menu.addMenu(mw._recent_menu)
        mw._config_delegate.refresh_recent_menu()

        file_menu.addSeparator()
        save_action = QAction(_("保存(&S)"), mw)
        save_action.setShortcut(QKeySequence(mw._settings.shortcuts["save"]))
        save_action.triggered.connect(mw._config_delegate.save_config)
        file_menu.addAction(save_action)

        save_as_action = QAction(_("另存为..."), mw)
        save_as_action.triggered.connect(mw._config_delegate.save_config_as)
        file_menu.addAction(save_as_action)

        history_action = QAction(_("配置历史与恢复..."), mw)
        history_action.triggered.connect(mw._config_delegate.show_config_history)
        file_menu.addAction(history_action)

        file_menu.addSeparator()
        import_action = QAction(_("导入配置包..."), mw)
        import_action.triggered.connect(mw._config_delegate.import_config_package)
        file_menu.addAction(import_action)

        export_action = QAction(_("导出配置包..."), mw)
        export_action.triggered.connect(mw._config_delegate.export_config_package)
        file_menu.addAction(export_action)

        file_menu.addSeparator()
        quit_action = QAction(_("退出(&Q)"), mw)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(mw.close)
        file_menu.addAction(quit_action)

        task_menu = menubar.addMenu(_("任务(&T)"))
        assert task_menu is not None

        # User preferences
        settings_menu = menubar.addMenu(_("设置(&S)"))
        assert settings_menu is not None
        self._add_language_menu(settings_menu)
        recheck_action = QAction(_("重新检测环境"), mw)
        recheck_action.triggered.connect(mw._env_checker.recheck_env)
        settings_menu.addAction(recheck_action)

        # ★ 2026-12-03：「检查更新」也放进设置菜单，紧邻「重新检测环境」。
        #
        #   它原本只在两处：托盘右键菜单 + 「帮助」菜单。但从可发现性看，
        #   它是一个**检查当前安装状态的维护动作**，与「重新检测环境」语义相邻；
        #   普通用户不会去「帮助」里找更新，也不会去右键托盘图标。
        #   帮助菜单那份**保留**（照常例），三处指向同一个回调。
        settings_update_action = QAction(_("检查更新..."), mw)
        settings_update_action.setToolTip(
            _("看看有没有新版本（不需先加载任务配置）")
        )
        settings_update_action.triggered.connect(mw._check_for_updates)
        settings_menu.addAction(settings_update_action)

        update_source_action = QAction(_("更新源..."), mw)
        update_source_action.triggered.connect(mw._chrome.configure_update_source)
        settings_menu.addAction(update_source_action)

        switch_project_action = QAction(_("切换工作区目录..."), mw)
        switch_project_action.triggered.connect(mw._env_checker.switch_project)
        settings_menu.addAction(switch_project_action)

        # I2：桌面快捷方式。欢迎弹窗只在首启问一次，错过了就没了 ⇒ 这里给一个
        # **显式**的重复入口。非 Windows 不出现（不是"出现但点了没用"）。
        from ...core.win_shortcut import is_platform_supported

        if is_platform_supported():
            shortcut_action = QAction(_("创建桌面快捷方式"), mw)
            shortcut_action.triggered.connect(mw._env_checker.create_desktop_shortcut)
            settings_menu.addAction(shortcut_action)

        mw._schedule_action = QAction(_("定时任务..."), mw)
        mw._schedule_action.triggered.connect(mw._manage_schedules)
        task_menu.addAction(mw._schedule_action)

        preflight_action = QAction(_("运行前检查与小样本试跑..."), mw)
        preflight_action.triggered.connect(mw._show_preflight)
        task_menu.addAction(preflight_action)
        self._add_sample_templates(task_menu)

        error_center_action = QAction(_("打开统一错误中心"), mw)
        error_center_action.triggered.connect(mw._open_error_center)
        task_menu.addAction(error_center_action)

        from ..views.task_tools import open_task_tools

        task_tools_action = QAction(_("模板、交付分析与恢复..."), mw)
        task_tools_action.triggered.connect(lambda: open_task_tools(mw))
        task_menu.addAction(task_tools_action)

        compare_runs_action = QAction(_("对比两次运行..."), mw)
        compare_runs_action.triggered.connect(mw._show_run_comparison)
        task_menu.addAction(compare_runs_action)

        plugin_action = QAction(_("插件管理与权限..."), mw)
        plugin_action.triggered.connect(mw._manage_plugins)
        task_menu.addAction(plugin_action)

        pdf_region_action = QAction(_("PDF 页面框选字段..."), mw)
        pdf_region_action.triggered.connect(lambda: mw._show_pdf_region_dialog())
        task_menu.addAction(pdf_region_action)

        recorder_action = QAction(_("录制网页操作..."), mw)
        recorder_action.setToolTip(_("打开浏览器，正常点击和输入；关闭窗口后自动写入当前配置"))
        recorder_action.triggered.connect(mw._record_browser_actions)
        task_menu.addAction(recorder_action)

        # ★ 2026-11-29：站点智能识别此前**没有任何 GUI 入口**。
        #
        # 整条链路是完整的（``main._inspect_site`` → ``config_manager.inspect_site``
        # → ``SiteInspectionWorker`` → ``on_site_inspected`` 弹出「页面类型 / CMS /
        # 分页 / 推荐模板 + 是否套用」的对话框），但**没有任何菜单项、按钮或
        # 快捷键触发它** ⇒ 用户只能走 CLI 的 ``templates inspect`` 拿到同样的信息。
        #
        # 判据：这是「能力齐了、缺一个入口」，接线上比删掉有价值 ——
        # 删掉等于把「识别页面类型并一键套用推荐模板」这个能力从桌面端拿走。
        inspect_action = QAction(_("智能识别站点并套用模板..."), mw)
        inspect_action.setToolTip(
            _("安全探测当前任务的网址：识别页面类型、CMS、分页线索，并推荐可套用的模板。")
        )
        inspect_action.triggered.connect(self._inspect_current_site)
        task_menu.addAction(inspect_action)

        settings_menu.addSeparator()
        ai_center_action = QAction(_("AI 服务中心..."), mw)
        ai_center_action.triggered.connect(mw._open_ai_service_center)
        settings_menu.addAction(ai_center_action)
        delivery_privacy_action = QAction(_("交付脱敏..."), mw)
        delivery_privacy_action.triggered.connect(self._edit_delivery_privacy)
        settings_menu.addAction(delivery_privacy_action)

        # Theme submenu
        theme_menu = QMenu(_("主题"), mw)
        for theme_name, theme_id in [(_("明亮"), "light"), (_("黑暗"), "dark"), (_("跟随系统"), "system")]:
            theme_action = QAction(theme_name, mw)
            theme_action.setData(theme_id)
            theme_action.triggered.connect(lambda checked, t=theme_id: mw._theme_manager.set_theme(t))
            theme_menu.addAction(theme_action)
        try:
            from ..design_system import plugin_theme_labels

            for label, theme_id in plugin_theme_labels():
                plugin_theme_action = QAction(label, mw)
                plugin_theme_action.setData(theme_id)
                plugin_theme_action.triggered.connect(
                    lambda checked, t=theme_id: mw._theme_manager.set_theme(t)
                )
                theme_menu.addAction(plugin_theme_action)
        except Exception:  # noqa: BLE001 - 插件主题缺失不影响内置主题
            pass
        settings_menu.addMenu(theme_menu)

        background_menu = QMenu(_("工作台背景"), mw)
        choose_background = QAction(_("选择本地图片或视频..."), mw)
        choose_background.triggered.connect(mw._select_workspace_background)
        background_menu.addAction(choose_background)
        background_settings = QAction(_("背景显示设置..."), mw)
        background_settings.triggered.connect(mw._show_workspace_background_settings)
        background_menu.addAction(background_settings)
        clear_background = QAction(_("清除工作台背景"), mw)
        clear_background.triggered.connect(mw._clear_workspace_background)
        background_menu.addAction(clear_background)
        settings_menu.addMenu(background_menu)

        # Accessibility submenu
        accessibility_menu = QMenu(_("无障碍与显示"), mw)
        for label, scale in ((_('紧凑 90%'), 90), (_('标准 100%'), 100), (_('大字体 125%'), 125), (_('特大字体 150%'), 150)):
            action = QAction(label, mw)
            action.triggered.connect(lambda _checked=False, value=scale: mw._theme_manager.set_interface_scale(value))
            accessibility_menu.addAction(action)
        accessibility_menu.addSeparator()
        contrast_action = QAction(_("高对比度"), mw)
        contrast_action.setCheckable(True)
        contrast_action.setChecked(mw._settings.high_contrast)
        contrast_action.toggled.connect(lambda value: mw._theme_manager.set_accessibility_option("high_contrast", value))
        accessibility_menu.addAction(contrast_action)
        color_action = QAction(_("色盲友好配色"), mw)
        color_action.setCheckable(True)
        color_action.setChecked(mw._settings.color_blind_friendly)
        color_action.toggled.connect(lambda value: mw._theme_manager.set_accessibility_option("color_blind_friendly", value))
        accessibility_menu.addAction(color_action)
        motion_action = QAction(_("减少动画"), mw)
        motion_action.setCheckable(True)
        motion_action.setChecked(mw._settings.reduced_motion)
        motion_action.toggled.connect(lambda value: mw._theme_manager.set_accessibility_option("reduced_motion", value))
        accessibility_menu.addAction(motion_action)
        settings_menu.addMenu(accessibility_menu)

        settings_menu.addSeparator()
        auto_open_action = QAction(_("任务完成后自动打开结果文件夹"), mw)
        auto_open_action.setCheckable(True)
        auto_open_action.setChecked(mw._settings.auto_open_result)
        auto_open_action.toggled.connect(lambda v: setattr(mw._settings, 'auto_open_result', v))
        settings_menu.addAction(auto_open_action)

        sound_action = QAction(_("任务完成声音提示"), mw)
        sound_action.setCheckable(True)
        sound_action.setChecked(mw._settings.sound_enabled)
        sound_action.toggled.connect(lambda v: setattr(mw._settings, 'sound_enabled', v))
        settings_menu.addAction(sound_action)

        dnd_action = QAction(_("请勿打扰模式"), mw)
        dnd_action.setCheckable(True)
        dnd_action.setChecked(mw._dnd_mode)
        dnd_action.setShortcut(QKeySequence(mw._settings.shortcuts["toggle_dnd"]))
        dnd_action.toggled.connect(mw._theme_manager.toggle_dnd)
        settings_menu.addAction(dnd_action)

        settings_menu.addSeparator()
        export_md_action = QAction(_("任务完成后自动导出 Markdown"), mw)
        export_md_action.setCheckable(True)
        export_md_action.setChecked(mw._settings.markdown_export_enabled)
        export_md_action.toggled.connect(lambda v: setattr(mw._settings, 'markdown_export_enabled', v))
        settings_menu.addAction(export_md_action)

        settings_menu.addSeparator()
        shortcuts_action = QAction(_("快捷键说明"), mw)
        shortcuts_action.triggered.connect(mw._help_dialogs.show_shortcuts)
        settings_menu.addAction(shortcuts_action)

        # 决策四 P1：功能设置页的原生依赖徽标 + 就地安装入口。
        # 「环境与依赖…」是**只读检测 + 主动安装**面板，与「运行能力与自包含组件…」
        # （纯文本快照）并存：前者可操作，后者是开发者向的完整清单。
        dependency_center_action = QAction(_("环境与依赖..."), mw)
        dependency_center_action.triggered.connect(mw._show_dependency_center)
        settings_menu.addAction(dependency_center_action)

        capabilities_action = QAction(_("运行能力与自包含组件..."), mw)
        capabilities_action.triggered.connect(mw._help_dialogs.show_capabilities)
        settings_menu.addAction(capabilities_action)

        about_action = QAction(_("关于"), mw)
        about_action.triggered.connect(mw._help_dialogs.show_about)
        settings_menu.addAction(about_action)

        # Help menu
        help_menu = menubar.addMenu(_("帮助(&H)"))
        assert help_menu is not None
        # ★ 2026-12-01：把「检查更新」放进菜单栏。
        #
        # 此前这个动作**只在系统托盘右键菜单里**（chrome.py:86）。后果：
        # ① 托盘不可用（部分精简桌面 / 被策略禁用）时**完全找不到入口**；
        # ② 普通用户不会去右键托盘图标找更新，等于「有能力、没入口」。
        # 用户的期待是「在应用内部找到更新按钮并一键更新」——那要求它出现在
        # 主界面可见路径上，而不是托盘二级菜单。
        update_action = QAction(_("检查更新..."), mw)
        update_action.setToolTip(_("检查新版本，并可在应用内一键更新（不会动你的工作区数据）"))
        update_action.triggered.connect(mw._check_for_updates)
        help_menu.addAction(update_action)
        help_menu.addSeparator()
        selector_help_action = QAction(_("选择器语法帮助"), mw)
        selector_help_action.triggered.connect(mw._help_dialogs.show_selector_help)
        help_menu.addAction(selector_help_action)
        quick_start_action = QAction(_("快速上手指南"), mw)
        quick_start_action.triggered.connect(mw._help_dialogs.show_quick_start)
        help_menu.addAction(quick_start_action)
        faq_action = QAction(_("常见问题"), mw)
        faq_action.triggered.connect(mw._help_dialogs.show_faq)
        help_menu.addAction(faq_action)
        help_center_action = QAction(_("搜索帮助中心"), mw)
        help_center_action.setShortcut(QKeySequence.StandardKey.HelpContents)
        help_center_action.triggered.connect(lambda: mw._help_center.focus_search())
        help_menu.addAction(help_center_action)
