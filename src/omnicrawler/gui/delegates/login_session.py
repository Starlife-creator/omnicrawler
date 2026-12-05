"""登录会话委托：把「登录会话」页装配进主窗口，并对外提供跳转入口。

页面本身的逻辑（状态机显示、桥接、列表、删除）都在
:class:`omnicrawler.gui.views.login_session.LoginSessionView`；委托只负责
"它在主窗口里的位置"、"配置怎么给它"，以及"怎么从别处跳过去"（U4 的联动）。
"""
from __future__ import annotations

from ...core.config import AppConfig
from ..i18n import _
from ..navigation import NavKey
from ..views.login_session import LoginSessionView
from ..widgets.toast import ToastManager
from ._base import _BaseDelegate


class LoginSessionDelegate(_BaseDelegate):
    """装配与导航联动（不放业务逻辑）。"""

    #: 配置缓存（见 :meth:`current_config`）。用类级默认值而不是重写 ``__init__``：
    #: 这样就不必在类型层再引一次 ``MainWindow`` —— 那条边会让本模块多一条进环的
    #: 依赖，而基类已经给了 ``self._mw`` 的完整类型。
    _cached_source: object | None = None
    _cached_config: AppConfig | None = None

    def setup(self) -> LoginSessionView:
        """创建页面（由 MainWindow 加入页面栈）。"""
        view = LoginSessionView(self.current_config, settings=self._mw._settings,
                                before_session_change=self.prepare_session_change, resume_task=self.resume_after_login)
        self.view = view
        return view

    def prepare_session_change(self, config: AppConfig) -> bool:
        return self._mw._task_runner.prepare_session_change(config.workspace)

    def resume_after_login(self, config: AppConfig) -> None:
        if self.current_config() is config:
            self._mw._run_delegate.run_task(resume=True)

    def current_config(self) -> AppConfig:
        """当前 GUI 项目状态 → 引擎侧 ``AppConfig``。

        ★ **同一份 GUI 配置下必须返回同一个对象**：视图靠对象身份判断"是否换了
        工作区"，只有换了才重建会话管理器。若每次调用都新建对象，进行中的登录
        会话会在下一拍被悄悄丢弃（窗口还开着，页面却不再认它）。

        缓存键是 GUI 配置对象的身份；保存/重载后由 :meth:`invalidate` 显式丢弃缓存
        （``MainWindow._bind_application_controllers`` 调用）。
        """
        source = self._mw._config
        if self._cached_config is None or source is not self._cached_source:
            self._cached_source = source
            self._cached_config = self._mw._login_app_config()
        return self._cached_config

    def invalidate(self) -> None:
        """丢弃配置缓存（配置保存/重载后调用）。"""
        self._cached_source = None
        self._cached_config = None

    def open_page(self, *, account: str = "", url: str = "") -> None:
        """跳到登录会话页并预填登录区（U4：任务命中 401 / 302→login 时调用）。

        未显式给出时按当前任务配置预填：账户取 ``session.name``，
        地址取第一个种子 URL（目标站点通常就是登录站点；用户可随手改）。
        """
        view = getattr(self, "view", None)
        if view is None:
            return
        if not account or not url:
            default_account, default_url = self._page_defaults()
            account = account or default_account
            url = url or default_url
        view.prefill(account=account, url=url)
        self._goto_login_page()

    def _goto_login_page(self) -> None:
        """按 NavKey 跳到登录会话页；该页不在导航里时给可操作提示。

        ★ 为什么不能用 NavIndex.LOGIN_SESSION：那是**静态行号**，由**完整**
        NAV_LAYOUT 派生（恒为 11），而侧栏实际行由
        visible_entries(navigation_capabilities()) 按能力过滤后算出。实测：

        * 未装 PDF 栈（多数源码安装）⇒ 第 11 行是 **YAML 编辑器**；
        * 便携包（QML 被 spec 排除）⇒ 第 11 行是 **「高级」分组标题**（不可选中）。

        两种情形下用户点「去登录」都被送到错误的页面。与 central_area 里
        _goto_nav_key / main._open_yaml_view 同一判据：身份用 key，
        行号由运行期映射表 _nav_row_by_key 查出。

        找不到 key 时**不静默失败**：给 Toast 提示（跳错页比不跳更糟，
        但"什么都没发生"同样不可接受——用户会以为按钮坏了）。
        """
        from .navigation_host import goto_nav

        if not goto_nav(self._mw, NavKey.LOGIN_SESSION):
            ToastManager.instance().warning(
                _("未能打开「登录会话」页：当前导航里没有该入口，请从侧栏手动进入。")
            )

    def _page_defaults(self) -> tuple[str, str]:
        config = self.current_config()
        session = config.section("session")
        account = str(session.get("name", "") or "")
        seeds = config.section("source").get("seeds")
        url = str(seeds[0]) if isinstance(seeds, (list, tuple)) and seeds else ""
        return account, url

    def shutdown(self) -> None:
        """窗口关闭时停掉轮询定时器（幂等）。"""
        view = getattr(self, "view", None)
        if view is not None:
            view.shutdown()
