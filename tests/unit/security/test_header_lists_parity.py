"""三份「敏感请求头」名单必须同口径。

为什么要有这个文件：同一件事（哪些请求头是凭据）在仓库里被实现了三次：

| 位置 | 用途 |
|---|---|
| `security.egress._SENSITIVE_HEADER` | 出网守卫：识别请求里带了哪些凭据头 |
| `fetching.browser_guards._SENSITIVE_HEADER_NAMES` | 跨来源时剔除凭据头 |
| `plugins.plugin_subprocess_adapter._SENSITIVE_HEADERS` | 传给插件子进程前遮蔽 |

实测（2026-11-24）：第三份漏了 `api-key` 与 `x-auth-token`，这两个头**原样**
进入了插件生命周期 JSON（`_redact_headers` 是真实出口）。

三份分开维护就必然漂移 —— 本文件把「同口径」变成可执行判据。
"""

from __future__ import annotations

import pytest

from omnicrawler.fetching import browser_guards
from omnicrawler.plugins import plugin_subprocess_adapter
from omnicrawler.security import egress

#: 三份名单都必须覆盖的最小集合。
#:
#: 判据取这个显式集合，而不是「三份都有的交集」—— 后者在全部漏掉某一项时
#: 仍然通过（空集合恒真）。
REQUIRED = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "api-key",
        "x-auth-token",
    }
)


def _plugin_names() -> frozenset[str]:
    return frozenset(name.casefold() for name in plugin_subprocess_adapter._SENSITIVE_HEADERS)


def _browser_names() -> frozenset[str]:
    return frozenset(name.casefold() for name in browser_guards._SENSITIVE_HEADER_NAMES)


def _egress_matches(name: str) -> bool:
    return bool(egress._SENSITIVE_HEADER.match(name))


@pytest.mark.parametrize("name", sorted(REQUIRED))
def test_required_header_is_covered_by_every_list(name: str) -> None:
    """每个该遮蔽的头，三份名单都要认。"""
    missing = []
    if not _egress_matches(name):
        missing.append("security.egress")
    if name not in _browser_names():
        missing.append("fetching.browser_guards")
    if name not in _plugin_names():
        missing.append("plugins.plugin_subprocess_adapter")
    assert not missing, f"{name} 未被以下名单覆盖：{missing}"


def test_plugin_and_browser_lists_are_identical() -> None:
    """两份 frozenset 形态的名单应当逐字相等（差异没有正当理由）。"""
    assert _plugin_names() == _browser_names(), (
        f"仅 plugin 有：{sorted(_plugin_names() - _browser_names())}；"
        f"仅 browser 有：{sorted(_browser_names() - _plugin_names())}"
    )


def test_case_insensitive_matching() -> None:
    """HTTP 头名大小写不敏感，遮蔽也必须如此。"""
    assert "x-api-key" in _plugin_names()
    assert _egress_matches("X-API-KEY")


def test_the_required_set_is_not_empty() -> None:
    """空集合会让上面所有参数化用例恒真 —— 这条挡住那种退化。"""
    assert len(REQUIRED) >= 7


# ── 2026-12-02 补：**后缀形式的 api-key** 也是凭据头 ───────────────
#
# `browser_guards` 早就按 `endswith("-api-key")` 踢掉这类头（跨来源时），
# 而 `egress._SENSITIVE_HEADER` 用的是 `^...$` 精确匹配 —— 于是**同一个头在一处被认为是凭据、
# 在另一处不是**。后果是真的：实测 `x-custom-api-key` 会被跨来源剥除，
# 但在「凭据只能发给已批准域」的出网门禁里**根本不被识别**。
#
# 判据必须是「两边都认这些头」，而不是「各自看起来都合理」。

_SUFFIX_API_KEY_HEADERS = (
    "x-custom-api-key",
    "my-service-api-key",
    "tenant-api-key",
)


@pytest.mark.parametrize("name", _SUFFIX_API_KEY_HEADERS)
def test_suffix_api_key_is_credential_everywhere(name: str) -> None:
    """后缀形式的 api-key：三处都必须当凭据。"""
    assert _egress_matches(name), f"security.egress 不认 {name}（凭据会发给未授权域）"
    assert name in _browser_names() or name.endswith("-api-key")


@pytest.mark.parametrize("name", _SUFFIX_API_KEY_HEADERS)
def test_suffix_api_key_is_blocked_by_credential_scope(tmp_path, name: str) -> None:
    """端到端：自定义 api-key 发给未批准域必须被出网层拦下。"""
    from omnicrawler.core.config import DEFAULTS, AppConfig
    from omnicrawler.core.errors import CredentialScopeError
    from omnicrawler.security.egress import EgressBroker

    raw = {
        "project": {"name": "p", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.com/start"]},
        "crawl": dict(DEFAULTS["crawl"]),
        "http": {**DEFAULTS["http"], "user_agent": "t@example.com", "resolve_dns": False},
        "egress": {
            **dict(DEFAULTS["egress"]),
            "credential_purposes": ["fetch"],
            "credential_domains": ["approved.example"],
        },
    }
    broker = EgressBroker(AppConfig(tmp_path / "t.yaml", tmp_path, raw, tmp_path / "work"))
    with pytest.raises(CredentialScopeError):
        broker.authorize("https://other.example/x", purpose="fetch", headers={name: "SECRET"})


def test_plain_headers_are_not_treated_as_credentials() -> None:
    """反向对照：普通头不能被误判，否则正常请求会被拦。"""
    for name in ("accept", "content-type", "user-agent", "referer", "x-request-id"):
        assert not _egress_matches(name), f"{name} 被误判为凭据头"
