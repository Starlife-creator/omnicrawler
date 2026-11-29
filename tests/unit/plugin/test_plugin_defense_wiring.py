"""plugin_defense 的四道纵深必须真的接在生产路径上（接线守卫）。

## 这个文件替代了什么

``test_plugin_defense.py` 测的是「防御函数算得对不对」。它全绿的同时，
生产代码**一次都没调用过**这四个函数 —— 属于「有代码有测试、没有防线」。

这里每一道都从**真实调用点**进入：

| 纵深 | 真实入口 | 判据 |
|---|---|---|
| D4.1 逃逸原语 | ``load_local_plugins`` | 见 ``test_loader_ast_escape_gate.py`` |
| D4.2 输出脱敏 | 插件崩溃的 stderr 尾部 | 见 ``test_plugin_crash_redaction.py`` |
| D4.3 配置零透传 | ``PluginSubprocessSession.start`` 的 spawn env | 本文件 |
| D4.5 磁盘 / temp 配额 | ``start`` 与 ``temp.open`` | 本文件 |
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from omnicrawler.plugins import plugin_defense


def test_spawn_env_has_no_host_config_keys() -> None:
    """D4.3：spawn env 白名单之外不得出现任何 OMNICRAWL_* 配置键。

    直接断言**真实构造函数** ``_subprocess_env()`` 的输出，而不是断言
    ``assert_no_config_leak`` 本身 —— 后者是判据，前者是被判的对象。
    """
    from omnicrawler.plugins.plugin_sandbox import _subprocess_env

    leaked = plugin_defense.assert_no_config_leak(_subprocess_env())
    assert leaked == [], f"子进程 env 泄漏宿主配置键: {leaked}"


def test_start_refuses_when_host_disk_is_full(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """D4.5：磁盘余量不足 → spawn 前 fail-closed（E_RESOURCE）。"""
    from omnicrawler.plugins.plugin_sandbox import PluginSubprocessSession

    (tmp_path / "p.py").write_text("def handle(op,p):\n    return {}\n", encoding="utf-8")
    session = PluginSubprocessSession(tmp_path, "p", timeout_seconds=5)

    monkeypatch.setattr(
        plugin_defense,
        "check_host_disk_free",
        lambda path, min_free_bytes=0: False,
    )
    with pytest.raises(RuntimeError, match="E_RESOURCE"):
        session.start()


def test_temp_quota_blocks_oversized_session_writes() -> None:
    """D4.5：temp.open 的累计写入受会话配额约束（超出 → E_QUOTA）。"""
    import base64

    from omnicrawler.plugins.plugin_broker import CapabilityBroker
    from omnicrawler.plugins.plugin_broker_contracts import CapabilityError, E_QUOTA

    broker = CapabilityBroker(
        permissions={"temp:write"},
        system_info={},
        temp_root=None,
    )
    # 把配额收窄到 16 字节，避免真的写 2 GB。
    # ``TempQuota.account`` 的语义是「**超过**才抛」，所以 8+8=16 恰好放行。
    broker._temp_quota = plugin_defense.TempQuota(quota_bytes=16)

    chunk = base64.b64encode(b"x" * 8).decode("ascii")
    broker.dispatch("temp.open", {"name": "a.bin", "content_b64": chunk})  # 8，未超
    broker.dispatch("temp.open", {"name": "b.bin", "content_b64": chunk})  # 16，恰好等于

    # 第三次写入 1 字节就把总量推到 17 > 16 —— 必须拒
    one = base64.b64encode(b"y").decode("ascii")
    with pytest.raises(CapabilityError) as excinfo:
        broker.dispatch("temp.open", {"name": "c.bin", "content_b64": one})
    assert excinfo.value.code == E_QUOTA


def test_temp_open_still_works_within_quota() -> None:
    """反向保护：配额没被写坏 —— 正常大小的写入必须成功且文件真的落盘。"""
    import base64

    from omnicrawler.plugins.plugin_broker import CapabilityBroker

    broker = CapabilityBroker(permissions={"temp:write"}, system_info={}, temp_root=None)
    result = broker.dispatch(
        "temp.open",
        {"name": "ok.txt", "content_b64": base64.b64encode(b"hello").decode("ascii")},
    )
    path = Path(result["path"])
    try:
        assert path.read_bytes() == b"hello"
    finally:
        broker.close()
