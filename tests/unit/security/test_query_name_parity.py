r"""扫描器与脱敏器必须共用**一份**参数名判定。

## 为什么

上一轮我给扫描器加了查询参数规则，用的是**子串匹配**：

    ?sort_key=name     -> ok=False   ← 误报
    ?filter_key=status -> ok=False   ← 误报
    ?keyboard=us       -> ok=False   ← 误报

这三个都是普通排序/过滤参数。而误报的后果不是「多提一句」：
它把**正常配置拦在发布前检查外面** —— `plan --output`、工作区导出、
市场导入全部跑不通，用户只会去改一个并不存在的问题。

## 一次对比把两边的错都曝了出来

把两份实现拿同一批参数名跑一遍（**10 处不一致**）：

    name            脱敏器  扫描器
    apikey           True     False   ← 真凭据被漏掉
    authorization    True     False   ← 真凭据被漏掉
    sort_key         True     False   ← 普通参数被误遮
    keyboard         True     False   ← 普通参数被误遮
    …

脱敏器用**子串匹配**（多遮），扫描器用**分段匹配**（漏报）。两份各错一半。

## 修法：合一份

`security.redaction.is_sensitive_query_name()` 成为**全仓唯一真源**：

- 分段精确匹配（`api_key` 的 `key` 段命中；`keyboard` 单一段不命中）；
- **显式反向清单**（`sort_key` / `keyboard` / `primary_key` …）；
- **不带分隔符的合写形态**（`apikey` / `authorization` …）单独列。

★ 后两条是必须的：只写分段匹配会把 `apikey` / `authorization` 漏掉（实测确认），
那两个是**真凭据**；而反向清单必须是「可审的固定几个」，不能演变成无底黑名单。

## 守卫（含反向断言）

- 两份实现对**同一批参数名**的判定必须完全一致（逐名对比）；
- `apikey` / `authorization` 必须被当成凭据；
- **反向对照**：`sort_key` / `keyboard` / `primary_key` 不得被当成凭据；
- **反向对照**：带 `?sort_key=` 的正常配置必须能通过扫描。
"""

from __future__ import annotations

from omnicrawler.security.redaction import is_sensitive_query_name, redact_log_text
from omnicrawler.security.security_audit import scan_config_text

_NAMES = [
    "token", "key", "api_key", "apikey", "access_key", "client_secret",
    "authorization", "x-api-key", "session_id", "cookie", "sig", "hmac", "jwt",
    "sort_key", "filter_key", "keyboard", "order_key", "primary_key",
    "foreign_key", "monkey", "page", "page_key", "id", "code", "nonce",
]


def test_redactor_and_scanner_agree_on_every_name() -> None:
    """★★ 核心：同一个名字，两边必须说同一件事。"""
    mismatches = [
        name
        for name in _NAMES
        if ("=<redacted>" in redact_log_text(f"https://h/x?{name}=v1"))
        != is_sensitive_query_name(name)
    ]
    assert not mismatches, f"两份实现对这些名字判定不一致：{mismatches}"


def test_compound_credential_names_are_caught() -> None:
    """★ `apikey` / `authorization` 是**真凭据** —— 分段匹配对它们失效。"""
    for name in ("apikey", "authorization", "accesstoken", "secretkey"):
        assert is_sensitive_query_name(name), f"{name} 没被当成凭据"


def test_benign_key_names_are_not_treated_as_credentials() -> None:
    """★ 反向对照：排序/过滤参数不得被当成凭据。"""
    for name in ("sort_key", "filter_key", "keyboard", "primary_key", "monkey"):
        assert not is_sensitive_query_name(name), f"{name} 被误判成凭据"


def test_benign_config_passes_the_scan() -> None:
    """★ 反向対照（端到端）：带 `?sort_key=` 的正常配置必须能通过扫描。

    这是上一轮误报的直接回归。
    """
    normal = 'source: {seeds: ["https://h/x?sort_key=name&filter_key=status"]}'
    assert scan_config_text(normal)["ok"] is True
    # 反向：真凭据仍必须被报
    assert scan_config_text('source: {seeds: ["https://h/x?api_key=sk-1"]}')["ok"] is False
