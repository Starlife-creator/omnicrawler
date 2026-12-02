"""robots.txt 加载失败的 `detail` 不得把凭据写进日志与审计。

## 为什么（实测）

用一个带凭据的种子 URL 跑 `run --json`：

    seeds: ["https://alice:tok_ABCDEF123456@nonexistent.invalid/x"]

stderr 里出现了这一行：

    WARNING robots.txt 加载失败 [other] https://alice:<redacted>@nonexistent.invalid:
            InvalidURL: nonnumeric port: 'tok_ABCDEF123456'

注意它的形状：**主机部分已经脱敏了**（`<redacted>`），
但**后半段 `detail` 没有** —— 因为它直接拿了 `str(exc)`，
而异常消息里带着原始 URL 的一段。

这一行同时去了两个地方：

1. **WARNING 日志**（用户可以把日志发给你排查）；
2. **审计事件**（`record_robots_issue`）—— 而审计链是 **append-only** 的。

★ 这比普通日志严重得多：日志可以轮转，**审计记录不能**。

## 修法

新增 `_redact_exception_text()`，`classify_robots_error` 的**每一个** `detail` 分支都过它：

- 丢掉 URL 的 userinfo 整段（与 `redact_url_for_audit` 同一取舍：连用户名也不留）；
- 把 `token=...` / `api_key=...` / `password=...` / `secret=...` 这类形式的值换成 `<redacted>`。

保留的是「**能定位来源**」—— 主机、错误类型、错误消息的形状都在，
不在的只有密码。

## 守卫

- 异常消息里带 userinfo ⇒ `detail` 里不得出现密码；
- 异常消息里带 `token=xxx` ⇒ 也不得出现；
- **反向对照**：不含凭据的普通错误消息不能被改得看不懂（不能一刀切成 `***`）。
"""

from __future__ import annotations

from omnicrawler.security.policy import classify_robots_error


def test_userinfo_password_never_reaches_detail() -> None:
    """★ 核心：异常消息里的 URL 凭据不得进 `detail`。"""
    exc = RuntimeError(
        "InvalidURL for https://alice:tok_ABCDEF123456@nonexistent.invalid/robots.txt"
    )
    _kind, detail = classify_robots_error(exc)
    assert "tok_ABCDEF123456" not in detail, f"凭据泄漏到了 detail：{detail}"
    # 但得能看出是哪个主机出了事。
    assert "nonexistent.invalid" in detail


def test_schemeless_userinfo_is_also_redacted() -> None:
    """★ ★ 真实形态：异常消息里的 URL 常常**不带 scheme**。

    实测（httpx/localhost 下的真实消息）：

        InvalidURL: nonnumeric port: 'tok_ABCDEF123456@nonexistent.invalid'

    这里没有 `scheme://` 前缀 —— 第一版只挡带 scheme 的形式，
    于是**修了但没修到**。这条就是为那次失败留的。
    """
    exc = RuntimeError("InvalidURL: nonnumeric port: 'tok_ABCDEF123456@nonexistent.invalid'")
    _kind, detail = classify_robots_error(exc)
    assert "tok_ABCDEF123456" not in detail, f"无 scheme 的 userinfo 仍在泄漏：{detail}"
    assert "nonexistent.invalid" in detail


def test_bare_token_in_message_is_redacted() -> None:
    """没有 scheme 的形式也要挡（`token=...` 这类）。"""
    exc = RuntimeError("auth failed: token=abc123SECRET api_key=xyz789")
    _kind, detail = classify_robots_error(exc)
    assert "abc123SECRET" not in detail
    assert "xyz789" not in detail


def test_plain_error_message_stays_readable() -> None:
    """★ 反向对照：不含凭据的错误不能被改得看不懂。"""
    exc = RuntimeError("connection reset by peer")
    kind, detail = classify_robots_error(exc)
    assert kind == "other"
    assert "connection reset by peer" in detail


def test_classification_kinds_are_unchanged() -> None:
    """分类语义不能因为脱敏而改变。"""
    import socket

    assert classify_robots_error(socket.gaierror("x"))[0] == "dns"
    assert classify_robots_error(TimeoutError("x"))[0] == "timeout"
    assert classify_robots_error(ValueError("x"))[0] == "parse"
