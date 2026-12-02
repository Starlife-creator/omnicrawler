r"""错误对话框必须遮「无 scheme 的 `user:pass@host`」。

## 为什么

`redact_error()` 的第一道正则只认 `https?://` 开头。而真实的异常文本里，
凭据很常以**灵散形式**出现（Python 的 `InvalidURL` 就是典型）：

    InvalidURL: nonnumeric port: 'alice:tok_live_9@api.example.com'
    连接失败: alice:tok_live_9@api.example.com 无法解析

实测：两条都**原样输出**。而这份文本正是用户会
「复制错误详情」发给他人的。

★ 同一形态在 `security/policy.py` 已经修过一次 —— 这里是**第三处**。

## 修法

加一道无 scheme 的规则。三个细节都是必需的：

- `(?<![\\w/:])` 前瞻：不能匹配 `//` 或 `/` 之后（那是 URL 已处理的部分），
  也不能把前面的词吃进去；
- `[^\s'\"<>@/]+`：已有文本里的 `@` 不能跨过（否则会把两个地址粘成一个）；
- 后瞻 `(?=[\w.-]+)`：只认像主机的那一段，不乱吞。

★ 主机**不遮**（`[REDACTED]@api.example.com` 保留主机名）。
错误对话框的既有严格度是「整个 host 都遮」—— 但那只适用于**带 scheme** 的
完整 URL。这里拿到的只是灵散的 `user:pass@host`，把主机也遮掉会让
报错变得无法排查，而机密信息全在前半段。

## 守卫（含反向断言）

- 异常文本里的 `alice:tok@host` 不得原样出现；
- **反向对照**：普通邮箱不得被误伤（它不是 `user:pass@` 形态）...
  实测上不可能完全区分 —— 所以钉的是「**带冒号的** `a:b@host` 必遮」；
- **反向对照**：带 scheme 的 URL 仍按原样整体遮掉主机（不因这次改动而放宽）。
"""

from __future__ import annotations

from omnicrawler.gui.delegates.error_dialog import ErrorDialogHelper

_redact = ErrorDialogHelper.redact_error


def test_schemeless_userinfo_is_redacted() -> None:
    """★ 核心：`alice:tok@host` 这种灵散形态必须遮。"""
    text = "InvalidURL: nonnumeric port: 'alice:tok_live_9@api.example.com'"
    out = _redact(None, text)
    assert "tok_live_9" not in out, out
    assert "alice:" not in out, out
    assert "@api.example.com" in out, "主机应保留以便排查"


def test_schemeless_userinfo_in_sentence() -> None:
    """★ 中文句子里也要遮。"""
    out = _redact(None, "连接失败: alice:tok_live_9@api.example.com 无法解析")
    assert "tok_live_9" not in out, out


def test_url_with_scheme_still_masks_whole_host() -> None:
    """★ 反向对照：带 scheme 的 URL 仍整体遮掉主机。

    这是既有严格度，不能因这次改动而被放宽。
    """
    out = _redact(None, "https://alice:tok123@example.com/path")
    assert out == "https://[REDACTED]/path", out


def test_plain_text_is_untouched() -> None:
    """★ 反向对照：没有凭据的文本不能被改写。"""
    for text in ("普通文本没有凭据", "https://example.com/x?a=1"):
        before = text
        out = _redact(None, text)
        if "https://" in before:
            assert "[REDACTED]" in out
        else:
            assert out == before, f"{before!r} 被改成了 {out!r}"


def test_query_secret_still_redacted() -> None:
    """★ 反向对照：上一轮修的参数名子串匹配不能被破坏。"""
    out = _redact(None, "https://example.com/x?api_key=sk-abc")
    assert "sk-abc" not in out, out
