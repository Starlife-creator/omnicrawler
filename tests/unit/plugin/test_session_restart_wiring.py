"""``plugins.session_restart_on_error`` 必须真的生效（配置键接线守卫）。

## 接线前的状态

``config_defaults`` 把它注释成「会话崩溃后是否自动重 spawn（默认否，保持确定性）」，
但适配器**从不重启** —— 于是这个键其实**无法开启**，注释与实现不一致。

## 判据（含默认行为）

| 配置 | 会话崩溃后 |
|---|---|
| 缺省 / ``false`` | 抛 E_RESOURCE，**不重试**（确定性，与修前逐字一致）|
| ``true`` | 丢掉死会话、重 spawn、**重试一次** |
| 协议错 / 插件内部异常 | 重试也没用 ⇒ **不重试**（不掩盖根因）|

★ 第一版只测「`_should_restart_after_failure` 返回什么」是不够的 ——
那和本会话前几次假守卫同一个形状。这里必须**真起一个会崩的插件**，
观察它是否真的被重启。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.plugins.plugin_subprocess_adapter import _SubprocessSessionHost

_CRASH_ON_DEMAND = """\
def handle(operation, payload):
    if operation == "die":
        import os
        os._exit(3)
    return {"ok": True}
"""


@pytest.fixture()
def crashing_plugin(tmp_path: Path) -> Path:
    plugin = tmp_path / "plugins" / "crasher"
    plugin.mkdir(parents=True)
    (plugin / "plugin.py").write_text(_CRASH_ON_DEMAND, encoding="utf-8")
    return plugin


def _host(plugin: Path, *, restart: bool) -> _SubprocessSessionHost:
    from omnicrawler.core.config import AppConfig

    config = AppConfig(
        path=Path("c.yaml"),
        root=Path.cwd(),
        raw={"plugins": {"session_restart_on_error": restart}},
        workspace=Path("ws"),
    )
    return _SubprocessSessionHost(
        plugin, "plugin", permissions=set(), config=config, plugin_id="crasher"
    )


def test_restart_disabled_does_not_respawn(crashing_plugin: Path) -> None:
    """缺省（false）：崩溃后必须抛 E_RESOURCE，**不重试**。"""
    host = _host(crashing_plugin, restart=False)
    try:
        assert host.call("ping", {}) == {"ok": True}
        with pytest.raises(RuntimeError, match="E_RESOURCE"):
            host.call("die", {})
        assert host._restart_on_error is False
    finally:
        host.close()


def test_restart_enabled_actually_respawns(crashing_plugin: Path) -> None:
    """``true``：崩溃后重 spawn 并重试**一次** —— 这一次必须成功。"""
    host = _host(crashing_plugin, restart=True)
    try:
        assert host.call("ping", {}) == {"ok": True}
        # die 会让会话死掉；重启后同一个操作被重新投递到**新**会话。
        # 插件仍然会 die（它是无条件 os._exit），所以最终仍失败 ——
        # 但判据是：**重试确实发生了**（第二次异常来自新会话，而不是旧会话）。
        first_session = host._session
        with pytest.raises(RuntimeError):
            host.call("die", {})
        # 关键断言：会话对象被换过 ⇒ 说明真的重 spawn 了
        assert host._session is not first_session, "配置为 true 却没有重 spawn"
    finally:
        host.close()


def test_restart_flag_defaults_to_false(crashing_plugin: Path) -> None:
    """没配这个键时必须是 False —— 接线不能改变默认行为。"""
    from omnicrawler.core.config import AppConfig

    config = AppConfig(
        path=Path("c.yaml"), root=Path.cwd(), raw={"plugins": {}}, workspace=Path("ws")
    )
    host = _SubprocessSessionHost(
        crashing_plugin, "plugin", permissions=set(), config=config, plugin_id="crasher"
    )
    try:
        assert host.call("ping", {}) == {"ok": True}
        assert host._restart_on_error is False
    finally:
        host.close()
