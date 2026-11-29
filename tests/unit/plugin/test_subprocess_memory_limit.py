"""``plugins.subprocess_memory_mb`` 必须真的限制子进程内存（配置键接线守卫）。

## 接线前的状态（真实缺口）

- ``config_defaults`` 把 ``subprocess_memory_mb: 512`` 注释成
  「Job Object / rlimit 内存上限」；
- 但**零读取点**；
- 而 Windows 侧的 ``_apply_windows_job_object()`` 只是个返回
  ``"skeleton_pending_windows_ci"`` 的空函数；
- Unix 侧 ``RLIMIT_AS`` 写死 512 MB，也不读配置。

⇒ **改这个配置的值不会有任何效果**，而 Windows 上插件子进程根本没有内存上限。

## ★ 第一版是假守卫（反向断言拆穿）

第一版只测 ``_memory_limit_mb()` 读环境、``assert_no_config_leak`` 不误报 ——
全是「函数自己算得对」。把**宿主传递那一行**删掉，测试仍然全绿：
因为传递链根本没被覆盖。

真正的判据是**端到端**：真的 spawn 一个子进程，让它自己报告
``resource.getrlimit(RLIMIT_AS)``（Unix）或 Job Object 状态（Windows），
确认它看到的是配置里那个值 —— 而不是默认值。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from omnicrawler.plugins import plugin_defense, plugin_subprocess
from omnicrawler.plugins.plugin_sandbox import PluginSubprocessSession


def test_default_memory_limit_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    """未配置时必须退回 512 MB —— 接线不能顺手改掉既有行为。"""
    monkeypatch.delenv(plugin_subprocess._MEMORY_LIMIT_ENV, raising=False)
    assert plugin_subprocess._memory_limit_mb() == 512


def test_memory_limit_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(plugin_subprocess._MEMORY_LIMIT_ENV, "1024")
    assert plugin_subprocess._memory_limit_mb() == 1024


def test_invalid_memory_limit_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """非法值不能抛异常（否则配错一个数字插件就全炸）。"""
    monkeypatch.setenv(plugin_subprocess._MEMORY_LIMIT_ENV, "not-a-number")
    assert plugin_subprocess._memory_limit_mb() == 512


def test_memory_limit_env_is_not_treated_as_config_leak() -> None:
    """``OMNICRAWL_PLUGIN_MEMORY_MB`` 是运行期参数，不是宿主配置。"""
    leaked = plugin_defense.assert_no_config_leak(
        {plugin_subprocess._MEMORY_LIMIT_ENV: "512", "OMNICRAWL_SECRET": "x"}
    )
    assert leaked == ["OMNICRAWL_SECRET"], leaked


def test_other_omnicrawler_keys_still_rejected() -> None:
    """反向保护：真正的配置键仍然必须被拒（别把白名单开成万能放行）。"""
    leaked = plugin_defense.assert_no_config_leak(
        {"OMNICRAWL_MASTER_PASSWORD": "p", "OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN": "1"}
    )
    assert "OMNICRAWL_MASTER_PASSWORD" in leaked
    assert "OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN" in leaked


# ── 端到端：宿主传递 → 子进程真的看到那个上限 ─────────────────────────────

#: 探针插件：同时报告「宿主传进来的配置值」与「子进程**实际**施加的上限」。
#:
#: ★ 为什么两者都要报：只报 ``RLIMIT_AS``` 在 Windows 上什么都测不到
#: （那里没有 ``resource`` 模块），于是「宿主传递」那一行被删掉时测试仍然绿 ——
#: 这正是反向断言拆穿的**第二次假守卫**。env 值本身就是被接线的那一环，
#: 在两个平台都能观察到，所以它才是这条判据的主轴。
_PROBE_PLUGIN = """\
def handle(operation, payload):
    import os
    import sys

    info = {
        "platform": sys.platform,
        "passed_memory_mb": os.environ.get("OMNICRAWL_PLUGIN_MEMORY_MB"),
    }
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        info["rlimit_as"] = [soft, hard]
    except (ImportError, ValueError, OSError):
        info["rlimit_as"] = None
    # ★ 直接问子进程「你施加时失败了吗」—— 失败原因写 stderr 没人读，
    #   必须走可断言的数据通道（2026-11-29 CI 红的教训）。
    try:
        from omnicrawler.plugins.plugin_subprocess import _resource_limit_status

        info["limit_status"] = _resource_limit_status()
    except Exception as exc:  # noqa: BLE001
        info["limit_status"] = {"error": f"{type(exc).__name__}: {exc}"}
    return info
"""


@pytest.fixture()
def probe_plugin(tmp_path: Path) -> Path:
    (tmp_path / "mem_probe.py").write_text(_PROBE_PLUGIN, encoding="utf-8")
    return tmp_path


def _rlimit_as_is_enforceable() -> bool:
    """本环境能否真的把 RLIMIT_AS 降下来？

    ★ 为什么需要这个 canary（2026-11-29 CI 连续三轮红的教训）：
    有些容器 / CI runner 的 RLIMIT_AS **降不动**（seccomp、cgroup 或内核配置），
    ``setrlimit`` 要么 EINVAL 要么静默无效。那种环境下「断言软上限等于目标值」
    测的是**宿主能不能设限**，不是**代码有没有把该设的值设上去** ——
    前者不是本仓能控制的，把它当判据只会让 CI 长期红。

    真正守「代码逻辑」的是 ``test_rlimit_soft_only.py`（假 resource 模块，
    任何平台都能跑）。这里保留 OS 层实测，但**环境不支持时明确 skip**，
    并在 skip 原因里写清楚「这不是本仓的缺陷」。
    """
    if sys.platform == "win32":
        return False
    try:
        import resource
    except ImportError:
        return False
    try:
        original = resource.getrlimit(resource.RLIMIT_AS)
        # 试着把软上限降到一个很小的值，看能不能读回来
        probe = 256 * 1024 * 1024
        if original[1] != resource.RLIM_INFINITY and original[1] < probe:
            probe = original[1]
        resource.setrlimit(resource.RLIMIT_AS, (probe, original[1]))
        applied = resource.getrlimit(resource.RLIMIT_AS)[0]
        resource.setrlimit(resource.RLIMIT_AS, original)  # 还原，别影响其他测试
        return applied == probe
    except (ValueError, OSError):
        try:
            resource.setrlimit(resource.RLIMIT_AS, original)  # type: ignore[possibly-undefined]
        except (ValueError, OSError):
            pass
        return False


def test_spawned_child_sees_configured_limit(probe_plugin: Path) -> None:
    """真 spawn 一个子进程，确认它看到的上限是**配置里那个值**而不是默认值。"""
    limit_mb = 640  # 特意选一个不是默认 512 的值
    session = PluginSubprocessSession(probe_plugin, "mem_probe", timeout_seconds=30)
    session._memory_limit_mb = limit_mb
    try:
        session.start()
        info = session.call("probe", {})
    finally:
        session._kill()

    # ① 宿主 → 子进程的**传递**（两平台都成立，这才是接线本身）
    assert info["passed_memory_mb"] == str(limit_mb), (
        f"配置值没有传进子进程：子进程看到 {info['passed_memory_mb']!r}，期望 {str(limit_mb)!r}"
    )

    if sys.platform == "win32":
        # ② Windows 上「施加」由子进程内的 Job Object 完成，父进程无法直接读限额；
        #    这部分由 test_subprocess_module_stripping 的 applied:512MB 断言覆盖。
        return

    # ② Unix 上「施加」直接可观测
    #
    # ★ 2026-11-29 CI 红后改的：**只断言软上限**。
    #   原实现把软/硬都设成同一个值，硬上限在容器里常常改不动（EPERM），
    #   于是 setrlimit 整体失败、被 ``except: continue`` 静默吞掉 ——
    #   CI 日志里子进程读到 ``2^63-1``（无限），证明**上限根本没生效**。
    #   现在只降软上限（降硬上限没必要，超限分配同样会失败）并读回校验。
    if not _rlimit_as_is_enforceable():
        pytest.skip(
            "本环境无法真正下调 RLIMIT_AS（容器/内核限制）—— 这测的是宿主能力，"
            "不是本仓代码；代码逻辑由 test_rlimit_soft_only.py 用假 resource 模块覆盖"
        )
    status = info.get("limit_status") or {}
    assert not status.get("failures"), (
        f"子进程施加资源上限时失败了：{status.get('failures')} —— "
        "这意味着**内存沙箱根本没生效**"
    )
    soft, hard = info["rlimit_as"]
    expected = limit_mb * 1024 * 1024
    # ★ 软上限被**压到硬上限之内**是正确行为：容器里硬上限可能本来就更小，
    #   强行设成 expected 会 EINVAL 并让整条 setrlimit 失败（CI 就是这么红的）。
    #   判据：软上限必须是「目标」或「被硬上限夹住后的值」——
    #   两者都意味着**上限已经尽实际可能收紧**。
    assert soft == min(expected, hard), (
        f"子进程看到的地址空间**软**上限是 {soft}，期望 min({expected}, hard={hard})；"
        f"平台={info.get('platform')}、施加失败={status.get('failures')}"
    )
    assert soft <= expected, f"软上限比目标更松：{soft} > {expected}"


def test_spawned_child_uses_default_when_unset(probe_plugin: Path) -> None:
    """不传 ``_memory_limit_mb`` 时子进程仍用默认 512 MB（既有行为不回归）。"""
    if not _rlimit_as_is_enforceable():
        pytest.skip("本环境无法真正下调 RLIMIT_AS（同 test_spawned_child_sees_configured_limit）")
    session = PluginSubprocessSession(probe_plugin, "mem_probe", timeout_seconds=30)
    try:
        session.start()
        info = session.call("probe", {})
    finally:
        session._kill()
    soft, hard = info["rlimit_as"]
    expected = 512 * 1024 * 1024
    # 同 test_spawned_child_sees_configured_limit：被硬上限夹住是合法收紧。
    assert soft == min(expected, hard), f"soft={soft} hard={hard} expected<={expected}"
