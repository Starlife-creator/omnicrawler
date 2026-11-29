"""``RLIMIT_AS`` 只能降**软**上限，降硬上限会在容器里失败并被静默吞掉。

## CI 三平台红暴露的真缺陷（2026-11-29）

原实现：

```python
_limits = {resource.RLIMIT_AS: (memory_bytes, memory_bytes), ...}
for limit, (soft, hard) in _limits.items():
    try:
        resource.setrlimit(limit, (soft, hard))
    except (ValueError, OSError):
        continue      # ← 静默吞掉
```

CI（ubuntu / macos）日志里子进程读到 ``RLIMIT_AS = 9223372036854775807``（无限）：

- 说明 ``setrlimit`` **失败了**；
- 而 ``except: continue`` 让它**没有任何人知道**；
- 于是「以为有内存沙箱、实际完全没有」。

根因：把**硬上限**也一起降到 512 MB。降硬上限在容器 / CI 里常被拒绝（EPERM），
而**降软上限就够了** —— 超限分配同样会 MemoryError，且随时可恢复。

## 判据（跨平台可跑，不依赖真的 Linux）

1. ``_limits``` 里 ``RLIMIT_AS`` 的硬上限项必须是 ``None``（= 保持原硬上限）；
2. 施加后必须**读回**校验；失败必须写 stderr（不得静默 continue）；
3. 用假 ``resource`` 模块模拟「硬上限已低于目标」的容器环境，确认**软上限仍然设上了**。

★ 第 3 条是关键：它在本机（Windows，无 ``resource``）也能跑，
把「只在 CI 才炸」的那条路径变成了本地可测的判据。
"""

from __future__ import annotations

import types
from typing import Any


def _fake_resource(*, hard_is_locked: bool) -> Any:
    """构造一个假 resource 模块：硬上限锁定（容器常见）或可改。

    模拟的行为是**真实内核语义**：降软上限总是允许；若硬上限被锁在某个值，
    试图把它改大/改小都会抛 PermissionError。
    """
    module = types.ModuleType("resource")
    module.RLIMIT_AS = 0
    module.RLIMIT_CPU = 1
    module.RLIMIT_NOFILE = 2
    module.RLIMIT_FSIZE = 3
    # 硬上限：容器里常见「很大但锁定」或「比目标小」
    state = {0: [10**9, 2**63 - 1], 1: [2**63 - 1, 2**63 - 1],
             2: [1024, 2**63 - 1], 3: [2**63 - 1, 2**63 - 1]}
    locked = {0: hard_is_locked, 1: False, 2: False, 3: False}

    def getrlimit(resource_id: int) -> tuple[int, int]:
        soft, hard = state[resource_id]
        return soft, hard

    def setrlimit(resource_id: int, limits: tuple[int, int]) -> None:
        soft, hard = limits
        current_soft, current_hard = state[resource_id]
        if hard > current_hard:
            raise PermissionError("cannot raise hard limit")
        if locked.get(resource_id) and hard != current_hard:
            # 容器里硬上限被锁定：任何改动都失败（这正是原来那条路径）
            raise PermissionError("hard limit is locked")
        state[resource_id] = [soft, min(hard, current_hard)]

    module.getrlimit = getrlimit
    module.setrlimit = setrlimit
    module._state = state  # type: ignore[attr-defined]
    return module


def test_rlimit_as_never_lowers_the_hard_limit() -> None:
    """★ 核心判据：RLIMIT_AS 的硬上限项必须保持原值（``None``），不要往下改。

    降硬上限没有必要，而且在容器里常被拒 —— 一旦被拒，
    整个 ``setrlimit`` 就失败，软上限也一起没了。
    """
    from omnicrawler.plugins import plugin_subprocess

    source = __import__("pathlib").Path(plugin_subprocess.__file__).read_text(encoding="utf-8")
    assert "RLIMIT_AS: (memory_bytes, None)" in source, (
        "RLIMIT_AS 的硬上限必须写成 None（保持原硬上限）"
    )


def test_soft_limit_is_applied_even_when_hard_limit_is_locked(monkeypatch) -> None:
    """★ 模拟容器：硬上限锁定 ⇒ 软上限**仍然必须设上**，失败必须留痕。"""
    from omnicrawler.plugins import plugin_subprocess

    fake = _fake_resource(hard_is_locked=True)
    monkeypatch.setitem(__import__("sys").modules, "resource", fake)
    monkeypatch.setenv(plugin_subprocess._MEMORY_LIMIT_ENV, "640")

    plugin_subprocess._apply_resource_limits()

    soft, hard = fake._state[0]
    assert soft == 640 * 1024 * 1024, f"软上限没有设上：{soft}"
    assert hard == 2**63 - 1, f"硬上限不该被试改：{hard}"
    assert not plugin_subprocess._LIMIT_FAILURES, plugin_subprocess._LIMIT_FAILURES


def test_soft_limit_is_clamped_when_hard_limit_is_lower(monkeypatch) -> None:
    """★ CI 真正的失败原因：**硬上限比目标更小**时，直设目标会 EINVAL。

    正确行为是把软上限压到硬上限之内（那已经是最紧的了），
    而不是整条 ``setrlimit`` 失败、留下「无上限」。
    """
    from omnicrawler.plugins import plugin_subprocess

    fake = _fake_resource(hard_is_locked=False)
    fake._state[0] = [2**63 - 1, 400 * 1024 * 1024]  # 硬上限只有 400MB
    monkeypatch.setitem(__import__("sys").modules, "resource", fake)
    monkeypatch.setenv(plugin_subprocess._MEMORY_LIMIT_ENV, "640")  # 目标 640MB

    plugin_subprocess._apply_resource_limits()

    soft, hard = fake._state[0]
    assert soft == 400 * 1024 * 1024, f"软上限应被压到硬上限：soft={soft}"
    assert hard == 400 * 1024 * 1024
    assert not plugin_subprocess._LIMIT_FAILURES, plugin_subprocess._LIMIT_FAILURES


def test_failure_is_reported_not_silently_swallowed(monkeypatch, capsys) -> None:
    """施加失败时必须写 stderr —— 静默失败等于「以为有沙箱、实际没有」。"""
    from omnicrawler.plugins import plugin_subprocess

    fake = _fake_resource(hard_is_locked=False)

    def always_fail(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("boom")

    fake.setrlimit = always_fail
    monkeypatch.setitem(__import__("sys").modules, "resource", fake)
    monkeypatch.setenv(plugin_subprocess._MEMORY_LIMIT_ENV, "640")

    plugin_subprocess._apply_resource_limits()

    captured = capsys.readouterr()
    assert "could not be applied" in captured.err, (
        f"失败被静默吞掉了，stderr 里没有留痕：{captured.err!r}"
    )
