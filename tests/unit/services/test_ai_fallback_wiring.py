"""``ai.fallback`` 必须真的生效（配置键接线守卫）。

## 接线前的状态

``ai.fallback: ["deterministic"]`` 在 ``config_defaults`` 里声明为「回退链」，
但**零读取点** —— `build_provider` 只解析一个 provider，失败就抛。
用户配了回退链，主 provider 一挂就整个 AI 功能不可用。

## 判据（含安全边界）

| 场景 | 期望 |
|---|---|
| 主 provider 网络失败 | 回退到链上下一个 |
| 主 provider 成功 | **不**碰后面的（不额外花钱）|
| `AIPrivacyBlockedError` | **立即抛出，绝不回退** |
| `TaskStoppedError` | **立即抛出，绝不回退** |
| 链上有未配置的名字 | 跳过，不整体失败 |
| 全部失败 | 抛**最后一个**异常（最贴近现状的根因）|

后三条（尤其隐私/取消）是安全边界：换一个 provider 不等于用户同意了外发。
"""

from __future__ import annotations

from typing import Any

import pytest

from omnicrawler.services.ai_providers import FallbackProvider


class _Provider:
    def __init__(self, name: str, *, error: BaseException | None = None) -> None:
        self.name = name
        self._error = error
        self.calls = 0

    def generate(self, messages: list[dict[str, str]], **kwargs: Any) -> Any:
        self.calls += 1
        if self._error is not None:
            raise self._error
        return type("Result", (), {"text": f"from-{self.name}", "name": self.name, "model": "m",
                                   "usage": {}, "raw": {}, "accounting": {}})()


def test_falls_back_on_network_error() -> None:
    primary = _Provider("primary", error=OSError("connection reset"))
    backup = _Provider("backup")
    result = FallbackProvider([primary, backup]).generate([{"role": "user", "content": "hi"}])
    assert result.text == "from-backup"
    assert primary.calls == 1 and backup.calls == 1


def test_primary_success_does_not_touch_backup() -> None:
    """主 provider 成功时**不**碰后面的 —— 否则每次请求都会多花一次配额。"""
    primary = _Provider("primary")
    backup = _Provider("backup")
    FallbackProvider([primary, backup]).generate([{"role": "user", "content": "hi"}])
    assert backup.calls == 0


def test_privacy_block_never_falls_back() -> None:
    """隐私拦截绝不回退 —— 换个 provider 不等于用户同意了外发。"""
    from omnicrawler.core.errors import AIPrivacyBlockedError

    primary = _Provider("primary", error=AIPrivacyBlockedError("隐私未开启"))
    backup = _Provider("backup")
    with pytest.raises(AIPrivacyBlockedError):
        FallbackProvider([primary, backup]).generate([{"role": "user", "content": "hi"}])
    assert backup.calls == 0, "隐私拦截后**不得**再试下一个 provider"


def test_task_stopped_never_falls_back() -> None:
    """用户取消绝不回退。"""
    from omnicrawler.core.errors import TaskStoppedError

    primary = _Provider("primary", error=TaskStoppedError("已停止"))
    backup = _Provider("backup")
    with pytest.raises(TaskStoppedError):
        FallbackProvider([primary, backup]).generate([{"role": "user", "content": "hi"}])
    assert backup.calls == 0


def test_all_failed_raises_the_last_error() -> None:
    """全失败时抛**最后一个** —— 保留最贴近现状的根因。"""
    primary = _Provider("primary", error=OSError("first"))
    backup = _Provider("backup", error=RuntimeError("second"))
    with pytest.raises(RuntimeError, match="second"):
        FallbackProvider([primary, backup]).generate([{"role": "user", "content": "hi"}])


def test_empty_chain_is_rejected() -> None:
    with pytest.raises(ValueError):
        FallbackProvider([])


# ── 配置 → 装配（第一版守卫漏掉的正是这里）────────────────────────────────
#
# 第一版只测 ``FallbackProvider`` 自身的行为，把 ``build_provider`` 里**装配回退链**
# 的那几行删掉，测试仍然全绿 —— 反向断言当场拆穿（本会话第 6 次假守卫）。
# 真正的判据必须穿过 ``ai_config` → ``build_provider`` 这一层。


def _ai_config(fallback: list[str]) -> dict[str, Any]:
    return {
        "mode": "enabled",
        "default_provider": "primary",
        "fallback": fallback,
        "providers": {
            "primary": {"base_url": "https://primary.example/v1", "api_key": "k1", "model": "m1"},
            "backup": {"base_url": "https://backup.example/v1", "api_key": "k2", "model": "m2"},
        },
    }


def test_build_provider_assembles_the_fallback_chain() -> None:
    """配置里写了 fallback ⇒ ``build_provider`` 必须返回 FallbackProvider。"""
    from omnicrawler.services.ai_providers import build_provider

    provider = build_provider(_ai_config(["backup"]))
    assert isinstance(provider, FallbackProvider), type(provider).__name__
    assert len(provider._providers) == 2, provider.name


def test_build_provider_without_fallback_returns_single_provider() -> None:
    """反向保护：没配 fallback 时行为与修前一致（不是 FallbackProvider）。"""
    from omnicrawler.services.ai_providers import build_provider

    provider = build_provider(_ai_config([]))
    assert not isinstance(provider, FallbackProvider), type(provider).__name__


def test_build_provider_skips_unknown_names_in_the_chain() -> None:
    """链上有拼错的名字 ⇒ 跳过，不整体失败（否则一个 typo 让 AI 全挂）。"""
    from omnicrawler.services.ai_providers import build_provider

    provider = build_provider(_ai_config(["typo-name", "backup"]))
    assert isinstance(provider, FallbackProvider)
    assert len(provider._providers) == 2, provider.name
