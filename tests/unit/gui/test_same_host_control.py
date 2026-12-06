"""「限制在同一站点」必须在界面、配置模型与 YAML 之间**真的接通**。

## 为什么要有这个文件

`crawl.same_host` 是**最基础的安全边界之一**（help_registry 自己的措辞），
默认值 `True` 写在 `core/config_defaults.py`。但在本轮之前它只存在于
`CrawlConfig.passthrough` —— GUI 既不建模、也不给控件：

* 用户在界面上**看不到**它当前是开还是关；
* 想关（明确的跨站采集）或想开（默认的安全行为）都**没有入口**；
* 打开一份 `same_host: false` 的配置，界面不会显示这个事实。

而 `help_registry` 里那条文案、以及 `field_spec.FIELD_HELP_IDS["same_host"]`
的映射**早就存在** —— 文案在说这件事，界面却没有钩子。
`integration/template/test_help_ux.py` 的断言
`bound == NON_OBVIOUS_CONTROL_HELP_IDS` 因此长期为红：

    Extra items in the right set: "crawl.same_host"

即「声明了帮助条目，但没有任何控件绑定它」。它一直只在 CI 上红，本地
`tests/unit` 跑不到。
"""

from __future__ import annotations

import importlib.util

import pytest

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None, reason="PySide6 required"
)


def test_config_model_has_same_host_field() -> None:
    """配置模型必须建模它（否则界面无从读写）。"""
    from omnicrawler.gui.core.config_model import CrawlConfig

    config = CrawlConfig()
    assert config.same_host is True, "默认必须与 core/config_defaults.py 的 same_host: True 一致"


def test_yaml_round_trip_keeps_same_host() -> None:
    """写进 YAML、再读回来，值不得被 passthrough 或默认值悄悄覆盖。"""
    pytest.importorskip("ruamel")
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    base = "project: {name: d, workspace: work}\nsource: {kind: static_html, seeds: [https://e.org/]}\n"

    config = from_yaml(base)
    config.same_host = False
    assert "same_host: false" in to_yaml(config).lower(), "关闭状态没有写进 YAML"

    reloaded = from_yaml(to_yaml(config))
    assert reloaded.same_host is False, "读回来又变回默认值 True"


def test_yaml_explicit_true_survives() -> None:
    base = (
        "project: {name: d, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://e.org/]}\n"
        "crawl: {same_host: true}\n"
    )
    pytest.importorskip("ruamel")
    from omnicrawler.gui.core.config_serializer import from_yaml

    assert from_yaml(base).same_host is True


def test_canvas_binds_a_help_tooltip_for_same_host(monkeypatch) -> None:
    """★ 装配守卫：主窗口里必须**真的**有一个绑定 `crawl.same_host` 的问号按钮。

    只测 config model 不够 —— 把界面控件删掉，那些测试照样绿。
    这里按主窗口的 `findChildren(HelpTooltip)` 断言绑定存在（与
    `test_help_ux` 同一口径，但这里单点失败时信息更直接）。
    """
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from omnicrawler.gui.main import MainWindow
    from omnicrawler.gui.widgets.help_tooltip import HelpTooltip

    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda self: None)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    try:
        bound = {button.help_id for button in window.findChildren(HelpTooltip)}
        assert "crawl.same_host" in bound, (
            "界面没有「限制在同一站点」的问号按钮 —— 安全边界仍然没有入口"
        )
    finally:
        app.processEvents()
        window.close()
        app.processEvents()


def test_canvas_checkbox_defaults_to_checked(monkeypatch) -> None:
    """默认勾选：与 `same_host: True` 一致；取消勾选才是明确的跨站动作。"""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QMessageBox

    from omnicrawler.gui.main import MainWindow

    monkeypatch.setattr(MainWindow, "_on_first_launch", lambda self: None)
    discard_prompts = []

    def discard_on_close(*args, **kwargs):
        discard_prompts.append((args, kwargs))
        return QMessageBox.StandardButton.Discard

    # This test deliberately edits a user setting; the real close dialog must
    # not wait for a click in the offscreen runner.
    monkeypatch.setattr(QMessageBox, "question", discard_on_close)
    app = QApplication.instance() or QApplication([])
    window = MainWindow()
    try:
        # 控件属于 TaskCanvas（`mw._task_canvas`），不是 MainWindow 自己。
        assert window._task_canvas._same_host_chk.isChecked() is True
        # 反向：取消勾选必须真的改到 config（否则控件是个摆设）。
        window._task_canvas._same_host_chk.setChecked(False)
        window._task_canvas._sync_form_to_config()
        assert window._task_canvas._config.same_host is False
    finally:
        app.processEvents()
        window.close()
        app.processEvents()
    assert len(discard_prompts) == 1
