"""错误对话框的凭据参数名必须按**子串**匹配。

## 为什么

`ErrorDialogHelper.redact_error()` 是「复制错误详情」按钮的内容 —— **用户会把它发给他人**。

旧实现的凭据正则要求参数名**完全等于**那几个词：

    [凭据正则：匹配的是参数名**完全等于** key/token/secret/password 等]

于是真实世界最常见的几种形态**全部漏掉**（实测）：

| 参数 | 旧行为 |
|---|---|
| `?token=` | 遮了 |
| `?api_key=` | **未遮** |
| `?apikey=` | **未遮** |
| `?access_token=` | **未遮** |
| `?client_secret=` | **未遮** |
| `?x-api-key=` | **未遮** |

只有完全命中的那几个词被遮。而 `api_key` 恰恰是最常见的写法。

## 修法（最小）

**只动参数名的匹配方式**（改成子串匹配），不动主机遮蔽与标记格式。

★ 为什么不顺手改成复用日志的 `redact_log_text()`：它会把主机从
「整体遮掉」放宽成「保留」，而错误报告是要发给**他人**的 ——
那是一次**隐私回退**，不能顺手带出去。（我第一版就是那么写的，
被两条既有测试当场拦下 —— 那两条测试定的正是这个严格度。）

## 守卫（含反向断言）

- 上表里 4 个旧行为“未遮”的参数名 ⇒ 现在必须被遮；
- **反向对照**：主机仍然整体遮掉（不得为了修参数而把它放宽）；
- **反向对照**：普通句子里的问号不得被误伤（`为什么失败了？`）；
- **反向对照**：不含凭据的参数（`?page=2`）保留。
"""

from __future__ import annotations

import importlib.util

import pytest

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("PySide6") is None, reason="PySide6 required"
)

_CRED = "sk-ERRDLG-9988"

#: 旧实现下**未遮**的参数名（实测得到）。
_FORMERLY_LEAKED = ("api_key", "apikey", "access_token", "client_secret", "x-api-key")


def _helper():
    from omnicrawler.gui.delegates.error_dialog import ErrorDialogHelper

    return ErrorDialogHelper.__new__(ErrorDialogHelper)


@pytest.mark.parametrize("name", _FORMERLY_LEAKED)
def test_prefixed_credential_names_are_now_redacted(name: str) -> None:
    """★ 核心：这些名字以前漏掉，现在必须被遮。"""
    out = _helper().redact_error(f"failed at https://h/x?{name}={_CRED}")
    assert _CRED not in out, f"{name} 仍在泄漏：{out}"


def test_host_remains_fully_masked() -> None:
    """★ 反向对照：修参数不能把主机的严格度放宽。"""
    out = _helper().redact_error("https://example.org/secret/path")
    assert "https://[REDACTED]" in out, f"主机未被整体遮掉：{out}"
    assert "example.org" not in out


def test_plain_questions_are_not_touched() -> None:
    """反向对照：普通问句里的问号不得被误伤。"""
    plain = "为什么失败了？请重试？这是普通句子。"
    assert _helper().redact_error(plain) == plain


def test_benign_query_params_survive() -> None:
    """反向对照：普通参数保留 —— 它们是排查靠的东西。"""
    out = _helper().redact_error("https://h/x?page=2")
    assert "page=2" in out


def test_token_still_redacted() -> None:
    """旧行为不能丢（完全命中的那些仍然要遮）。"""
    out = _helper().redact_error(f"failed?token={_CRED}&page=2")
    assert _CRED not in out
    assert "page=2" in out
