"""Shared weak-window lifetime, independent of the window's concrete interface."""
from __future__ import annotations

import weakref
from typing import cast

from ..i18n import _


class _WindowDelegate[Host]:
    def __init__(self, mw: Host) -> None:
        self._mw = mw

    #: 同 shortcuts：weakref 存在**不同名**的内部键上（委托目前不是 QObject 子类，
    #: 同名也正常，但与 QObject 侧保持同一约定，避免以后改成 QObject 时踩坑）。
    _MW_REF_KEY = "_mw_weak"

    @property
    def _mw(self) -> Host:
        """按需还原主窗口。

        ★ 只持 weakref（回收契约，见 tests/unit/gui/test_widget_reaping_contract.py）：
        主窗口持有全部委托，委托若再强引用主窗口就成环 ⇒ Qt 控件回收不掉，
        离屏用例逐条累积把整套拖慢数倍。
        """
        window = self.__dict__[self._MW_REF_KEY]()
        if window is None:
            raise RuntimeError(_("主窗口已销毁，委托不再可用"))
        return cast("Host", window)

    @_mw.setter
    def _mw(self, value: Host) -> None:
        try:
            self.__dict__[self._MW_REF_KEY] = weakref.ref(value)
        except TypeError:
            # 不可弱引用的对象（测试桩等）⇒ 退回强引用：显式声明这条兼容边界的代价，
            # 但不让"桩对象"把调用方拦在门外（真实主窗口是 QObject，可弱引用）。
            self.__dict__[self._MW_REF_KEY] = lambda: value
