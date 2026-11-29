"""加载路径必须拒绝「沙箱逃逸原语」（D4.1 接线守卫）。

## 这个文件替代了什么

``plugin_defense.validate_entry_ast`` 早就有实现、有 3 条单测，
但**加载器一次都没调用过**。单测证明的是「函数会对这段源码报错」，
证明不了「这段源码真的进不来」。

所以这里不走 ``validate_entry_ast`` 的单元入口，而是走**真实加载路径**
``load_local_plugins`` —— 只有让文件真的落盘、真的被加载器读，判据才有意义。

## 判据为什么用 ``fail_open=True``

加载器把单个插件的异常收进 ``registry.plugin_errors``（``fail_open`` 的语义是
「一个插件坏了不拖垮整批」，**不是**安全放行）。用 fail_open 才能在同一次加载里
同时观察「坏的被拒」与「好的照常载入」。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.plugins.plugins import (
    SIGNATURE_POLICY_DEVELOPER,
    Registry,
    load_local_plugins,
)

pytestmark = pytest.mark.plugin_contract

#: 契约 2 的形状（顶层 handle）—— 保证它先过形状判定，
#: 从而真正走到逃逸原语那一步，而不是在更早的关卡被别的理由拒掉。
_ESCAPE_PLUGIN = """\
PLUGIN_METADATA = {'name': 'escape_demo', 'version': '1.0',
                   'execution_mode': 'subprocess', 'plugin_types': ['source'],
                   'permissions': []}


def handle(operation, payload):
    return {'chain': ''.__class__.__mro__[1].__subclasses__()}
"""

_CLEAN_PLUGIN = """\
PLUGIN_METADATA = {'name': 'clean_demo', 'version': '1.0',
                   'execution_mode': 'subprocess', 'plugin_types': ['source'],
                   'permissions': []}


def handle(operation, payload):
    return {'ok': True}
"""


def _write(root: Path, name: str, body: str) -> None:
    directory = root / "plugins" / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.py").write_text(body, encoding="utf-8")


def _load(root: Path) -> Registry:
    registry = Registry()
    load_local_plugins(
        registry,
        ["plugins/"],
        root,
        signature_policy=SIGNATURE_POLICY_DEVELOPER,
        fail_open=True,
    )
    return registry


def test_escape_primitive_plugin_is_rejected(tmp_path: Path) -> None:
    _write(tmp_path, "escape_demo", _ESCAPE_PLUGIN)
    registry = _load(tmp_path)

    messages = "\n".join(str(item.get("error", "")) for item in registry.plugin_errors)
    assert "逃逸原语" in messages, f"逃逸原语必须被点名拒绝，实际错误记录: {messages!r}"
    assert "__class__" in messages or "__mro__" in messages, messages
    assert "escape_demo" not in registry.sources, "被拒的插件不得进入注册表"


def test_clean_plugin_still_loads(tmp_path: Path) -> None:
    """反向保护：别把正常插件一起拒了（否则这条门禁只会制造假红）。"""
    _write(tmp_path, "clean_demo", _CLEAN_PLUGIN)
    registry = _load(tmp_path)

    messages = "\n".join(str(item.get("error", "")) for item in registry.plugin_errors)
    assert "逃逸原语" not in messages, messages
    assert "clean_demo" in registry.sources, f"干净插件应正常载入，错误记录: {messages!r}"
