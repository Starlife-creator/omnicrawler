"""QSettings 封装模块。

管理应用持久化设置：最近文件、主题、快捷键、项目根目录、隐私选项等。
"""

import os
from typing import Optional, TypeVar, cast

from PySide6.QtCore import QSettings

SETTINGS_ORG = "OmniCrawler"
SETTINGS_APP = "OmniCrawlerGUI"


#: 读取值的类型参数：由调用点传入的 ``value_type`` 推出来。
#: 这让 ``_value`` / ``value`` 能把「返回什么类型」传递给调用方——
#: 否则它们返回 ``Any``，35 个属性的 ``no-any-return`` 会全部触发。
_T = TypeVar("_T")


def make_qsettings(org: str = SETTINGS_ORG, app: str = SETTINGS_APP) -> QSettings:
    """构造便携安全的 QSettings 实例。

    源码模式回退到 Qt 默认（注册表 / INI 由平台决定）；冻结便携模式下
    一律落到应用数据根内的 INI——与 F53 同语义（脱离注册表，同机多份
    便携包互不串扰）。注意：``QSettings.setPath``/``setDefaultFormat``
    对 ``QSettings(org, app)`` 构造在 Windows 上不生效（仍走注册表），
    必须用带路径的构造才能真正落盘。
    """
    from ..core.runtime_paths import is_frozen, portable_data_root

    if is_frozen():
        root = portable_data_root()
        settings_dir = root / ".omnicrawler" / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        return QSettings(str(settings_dir / f"{org}-{app}.ini"), QSettings.Format.IniFormat)
    return QSettings(org, app)


GUI_LANGUAGE_KEY = "ui/language"
UPDATE_FEED_URL_KEY = "self_update/feed_url"


def apply_saved_gui_language() -> None:
    from ..i18n import get_available_languages, set_language

    if "OMNICRAWL_LANG" in os.environ:
        return
    selected = AppSettings.instance().value(GUI_LANGUAGE_KEY, "", str)
    if selected in get_available_languages():
        set_language(selected)


class AppSettings:
    """应用设置管理器，封装 QSettings 读写。"""

    _instance: Optional["AppSettings"] = None

    def __init__(self) -> None:
        from ..core.runtime_paths import is_frozen, portable_data_root

        if is_frozen():
            # F53：便携版设置落在程序数据目录的 INI，脱离 HKCU 注册表，
            # 同机解压多份便携包互不串扰配置/历史/结果。
            ini_path = portable_data_root() / "settings.ini"
            self._settings = QSettings(str(ini_path), QSettings.Format.IniFormat)
        else:
            self._settings = make_qsettings(SETTINGS_ORG, SETTINGS_APP)
        # Sandboxed Windows sessions can deny registry writes.  Keep settings
        # functional for the active session rather than silently ignoring user
        # actions such as theme and accessibility changes.
        self._session_values: dict[str, object] = {}

    # PySide6 的 QSettings.value(type=) 仅接受白名单类型（str/int/float/bool/
    # bytes/list 及 Qt 派生类型），传 dict/自定义类型会抛 TypeError。
    # PyQt6 时代允许任意 type= 参数，迁移到 PySide6 时须在此收敛（第 39 轮
    # 核实的枚举/API 差异雷区之一）。
    _QSETTINGS_TYPE_WHITELIST = (str, int, float, bool, bytes, list)

    def _value(self, key: str, default: _T, value_type: type[_T]) -> _T:
        if key in self._session_values:
            # 会话回退值由 ``_set_value`` 原样存入，类型由调用方保证。此处**刻意不做**
            # isinstance 收敛：保持既有语义——若读取端声明的类型与存入类型不一致，
            # 仍是「原样返回」而不是「静默换成默认值」。
            return cast("_T", self._session_values[key])
        try:
            if value_type in self._QSETTINGS_TYPE_WHITELIST:
                # QSettings.value(type=) 已按白名单类型返回值，无需二次收敛。
                return cast("_T", self._settings.value(key, default, type=value_type))
            # 非白名单类型：取出原始值后手动做类型收敛（如 dict/list-of-dict）
            raw = self._settings.value(key, default)
        except RuntimeError:
            # §A-22：Qt 侧对象可能已被销毁（测试、插件重载、「退出到启动器」后重建应用）。
            # 会话回退里若没有该键，就回落默认值——不要把一个已失效的底层对象
            # 变成调用方要处理的异常。
            return default
        if isinstance(raw, value_type):
            return raw
        return default

    def _set_value(self, key: str, value: object) -> None:
        self._session_values[key] = value
        try:
            if self._settings.isWritable():
                self._settings.setValue(key, value)
        except RuntimeError:
            # The session fallback remains valid if Qt has disposed QSettings.
            pass

    # ---- S3.1.16：公共读写接口（消费方不再直调私有方法） ----

    def value(self, key: str, default: _T, value_type: type[_T]) -> _T:
        return self._value(key, default, value_type)

    def set_value(self, key: str, value: object) -> None:
        self._set_value(key, value)

    @property
    def update_feed_url(self) -> str:
        return self.value(UPDATE_FEED_URL_KEY, "", str)

    @update_feed_url.setter
    def update_feed_url(self, value: str) -> None:
        self.set_value(UPDATE_FEED_URL_KEY, value)

    @classmethod
    def reset(cls) -> None:
        """丢弃当前单例（数据模式变更后重建，使 settings.ini 落新数据根）。"""
        cls._instance = None

    @classmethod
    def instance(cls) -> "AppSettings":
        if cls._instance is None:
            cls._instance = cls()
        else:
            # Qt 会在 QApplication 销毁时清理其 C++ 侧对象。测试、插件重载和
            # “退出到启动器”场景可能在同一 Python 进程内重新创建应用，此时
            # Python 单例仍在，但内部 QSettings 已失效。
            try:
                cls._instance._settings.status()
            except RuntimeError:
                cls._instance = cls()
        return cls._instance

    # ---- 项目根目录 ----
    @property
    def project_root(self) -> str:
        return self._value("project/root", "", str)

    @project_root.setter
    def project_root(self, value: str) -> None:
        self._set_value("project/root", value)

    # ---- omnicrawler 命令路径 ----
    @property
    def omnicrawler_path(self) -> str:
        return self._value("omnicrawler/path", "omnicrawler", str)

    @omnicrawler_path.setter
    def omnicrawler_path(self, value: str) -> None:
        self._set_value("omnicrawler/path", value)

    @property
    def omnicrawler_version(self) -> str:
        return self._value("omnicrawler/version", "", str)

    @omnicrawler_version.setter
    def omnicrawler_version(self, value: str) -> None:
        self._set_value("omnicrawler/version", value)

    # ---- 最近文件 ----
    @property
    def recent_files(self) -> list[str]:
        value = self._value("recent/files", [], list)
        return [str(p) for p in value if isinstance(p, str)]

    def add_recent_file(self, filepath: str) -> None:
        files = self.recent_files
        files = [f for f in files if f != filepath]
        files.insert(0, filepath)
        self._set_value("recent/files", files[:5])

    def clear_recent(self) -> None:
        """清除最近文件列表（公开接口，封装底层存储细节）。"""
        self._session_values.pop("recent/files", None)
        try:
            self._settings.remove("recent/files")
        except RuntimeError:
            pass

    # ---- 主题 ----
    @property
    def theme(self) -> str:
        return self._value("appearance/theme", "light", str)

    @theme.setter
    def theme(self, value: str) -> None:
        self._set_value("appearance/theme", value)

    @property
    def workspace_background_path(self) -> str:
        """Host-owned local background selected without any plugin."""

        return self._value("appearance/workspace_background_path", "", str)

    @workspace_background_path.setter
    def workspace_background_path(self, value: str) -> None:
        self._set_value("appearance/workspace_background_path", value)

    # ---- 快捷键 ----
    @property
    def shortcuts(self) -> dict[str, str]:
        defaults = {
            "command_palette": "Ctrl+K",
            "save": "Ctrl+S",
            "run": "Ctrl+R",
            "stop": "Ctrl+Shift+S",
            "toggle_editor": "Ctrl+E",
            "open_templates": "Ctrl+T",
            "refresh": "F5",
            "format_yaml": "Ctrl+Shift+F",
            "toggle_dnd": "Ctrl+Shift+M",
        }
        stored = self._value("shortcuts", defaults, dict)
        return {**defaults, **{k: v for k, v in stored.items() if isinstance(v, str)}}

    def set_shortcut(self, key: str, sequence: str) -> None:
        """持久化单个快捷键绑定（§A-43）。

        此前 `GlobalShortcutManager.rebind()` 只改了 QAction 的快捷键，从不写回设置，
        重启后用户的自定义绑定会静默丢失。
        """
        current = dict(self._value("shortcuts", {}, dict))
        current[key] = sequence
        self._set_value("shortcuts", current)

    # ---- 模板收藏 ----
    @property
    def favorite_templates(self) -> list[str]:
        stored = self._value("templates/favorites", [], list)
        if not isinstance(stored, list):
            return []
        return [str(item) for item in stored if isinstance(item, str)]

    @favorite_templates.setter
    def favorite_templates(self, value: list[str]) -> None:
        self._set_value("templates/favorites", sorted({str(item) for item in value}))

    # ---- 隐私选项 ----
    # C-#3：默认口径——日志/导出中的个人标识默认脱敏开启；崩溃上报默认关闭
    # （当前版本无遥测/上报通道，开关仅作为设置层契约留存，消费链路待接线）。
    @property
    def privacy_redact_enabled(self) -> bool:
        return self._value("privacy/redact_enabled", True, bool)

    @privacy_redact_enabled.setter
    def privacy_redact_enabled(self, value: bool) -> None:
        self._set_value("privacy/redact_enabled", bool(value))

    @property
    def crash_report_enabled(self) -> bool:
        return self._value("privacy/crash_report", False, bool)

    @crash_report_enabled.setter
    def crash_report_enabled(self, value: bool) -> None:
        self._set_value("privacy/crash_report", bool(value))

    # ---- 体验选项 ----
    @property
    def auto_open_result(self) -> bool:
        return self._value("behavior/auto_open_result", False, bool)

    @auto_open_result.setter
    def auto_open_result(self, value: bool) -> None:
        self._set_value("behavior/auto_open_result", value)

    @property
    def ui_mode(self) -> str:
        value = self._value("appearance/ui_mode", "simple", str)
        return value if value in {"simple", "professional", "developer"} else "simple"

    @ui_mode.setter
    def ui_mode(self, value: str) -> None:
        self._set_value("appearance/ui_mode", value)

    @property
    def sound_enabled(self) -> bool:
        return self._value("behavior/sound_enabled", True, bool)

    @sound_enabled.setter
    def sound_enabled(self, value: bool) -> None:
        self._set_value("behavior/sound_enabled", value)

    @property
    def dnd_enabled(self) -> bool:
        return self._value("behavior/dnd_enabled", False, bool)

    @dnd_enabled.setter
    def dnd_enabled(self, value: bool) -> None:
        self._set_value("behavior/dnd_enabled", value)

    @property
    def markdown_export_enabled(self) -> bool:
        """任务完成后是否自动导出 Markdown。"""
        return self._value("export/markdown_enabled", False, bool)

    @markdown_export_enabled.setter
    def markdown_export_enabled(self, value: bool) -> None:
        self._set_value("export/markdown_enabled", value)

    # ---- 代理池（凭据密封出口）----
    #
    # ★ 2026-12-05：原「反检测/隐身」9 个属性（stealth_level / *_override /
    # *_noise / *_spoof）**已删除**，连同它们唯一读取点
    # gui/views/stealth_settings.py（该对话框整体归档）。它们对应的是
    # 「伪造一个不存在的设备/身份」，不是呈现层修正 —— 删除是收敛判据的要求。
    # 呈现层修正只由任务配置 browser.stealth_level 控制（见 config_defaults）。
    @property
    def proxy_list(self) -> str:
        """已存 `secret://settings.proxy_list` 引用的**只读解引用**（无写入方）。

        ★ 2026-12-05 结论（不是待决策）：本属性**保留为只读解引用**，理由与边界如下。

        **删掉它的风险**：用户既有 INI 里可能存着 `secret://settings.proxy_list`
        （由已归档的 `gui/views/stealth_settings.py` 写入）。属性一旦消失，
        那个引用串就再也解不回来 —— 用户的代理凭据等于被锁死在凭据库里，
        而 UI 侧看不到任何提示。这是**不可逆的数据损失**，不能接受。

        **保留它不构成「代理轮换能力仍在」的假象**：代理轮换（`ProxyRotator`、
        `proxy/strategy`、`proxy/rotate_every_n`）已整体删除，本属性只做
        「引用 → 明文」的单向还原，**不选代理、不轮换、不写回**。
        真正的代理配置入口是任务 YAML 的 `http.proxy`（经 NetworkTargetPolicy 校验）。

        **凭据密封的现状（如实记录）**：
          * 「写入时密封」这一层随对话框一起没了 —— 现在**没有**任何 GUI 入口会
            把含凭据的代理写进 INI，所以也不存在「GUI 会写明文」的新风险；
          * 「扫描时告警」这一层仍在 —— `security/security_audit.py` 的
            `proxy_credentials` 检测会把 YAML 里 `user:pass@host` 形态的代理判为
            error（实测：明文凭据 `ok=False`，`secret://` 引用与无凭据代理 `ok=True`）。
          * 因此用户手写 `http.proxy: "http://user:pass@host:8080"` 的后果是：
            能写进 YAML、能跑、但**导出/扫描时被 audit 拦下**并要求改用 `secret://`。
        """
        value = self._value("proxy/list", "", str)
        if value and value.startswith("secret://"):
            # S2.2.2 出口解引用：INI 只存引用，此处还原明文；
            # 解引用失败（store 被删/密钥丢失）返回空串，不泄漏引用串给 UI。
            from ..core.credentials import get_secret

            try:
                return get_secret(value[len("secret://") :])
            except Exception:
                return ""
        return value

    # ---- 变更监控 ----
    @property
    def monitor_rules(self) -> list:
        return self._value("monitor/rules", [], list)

    @property
    def monitor_enabled(self) -> bool:
        return self._value("monitor/enabled", True, bool)

    @property
    def monitor_desktop_notify(self) -> bool:
        return self._value("monitor/desktop_notify", True, bool)

    @property
    def monitor_sound_notify(self) -> bool:
        return self._value("monitor/sound_notify", False, bool)

    @property
    def is_first_launch(self) -> bool:
        return self._value("app/first_launch", True, bool)

    @is_first_launch.setter
    def is_first_launch(self, value: bool) -> None:
        self._set_value("app/first_launch", value)

    @property
    def has_run_history(self) -> bool:
        return self._value("app/has_run_history", False, bool)

    @has_run_history.setter
    def has_run_history(self, value: bool) -> None:
        self._set_value("app/has_run_history", value)

    @property
    def env_checked(self) -> bool:
        return self._value("env/checked", False, bool)

    @env_checked.setter
    def env_checked(self, value: bool) -> None:
        self._set_value("env/checked", value)

    @property
    def interface_scale(self) -> int:
        return max(80, min(160, self._value("accessibility/scale", 100, int)))

    @interface_scale.setter
    def interface_scale(self, value: int) -> None:
        self._set_value("accessibility/scale", max(80, min(160, value)))

    @property
    def high_contrast(self) -> bool:
        return self._value("accessibility/high_contrast", False, bool)

    @high_contrast.setter
    def high_contrast(self, value: bool) -> None:
        self._set_value("accessibility/high_contrast", value)

    @property
    def color_blind_friendly(self) -> bool:
        return self._value("accessibility/color_blind_friendly", False, bool)

    @color_blind_friendly.setter
    def color_blind_friendly(self, value: bool) -> None:
        self._set_value("accessibility/color_blind_friendly", value)

    @property
    def reduced_motion(self) -> bool:
        return self._value("accessibility/reduced_motion", False, bool)

    @reduced_motion.setter
    def reduced_motion(self, value: bool) -> None:
        self._set_value("accessibility/reduced_motion", value)

    # ---- 任务历史清理 ----
    @property
    def history_max_entries(self) -> int:
        return self._value("history/max_entries", 100, int)

    @property
    def history_max_days(self) -> int:
        return self._value("history/max_days", 30, int)

    def sync(self) -> None:
        try:
            self._settings.sync()
        except RuntimeError:
            # §A-22：QSettings 已销毁时没有可落盘的内容，静默跳过（与 _set_value 同策略）。
            pass
