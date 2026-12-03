"""日志里的**敏感查询参数**必须脱敏 —— `PRIVACY.md` 已经承诺了这件事。

## 为什么

`docs/PRIVACY.md` §1 核心承诺写着：

> 写入日志与诊断包的 URL 会自动脱敏域名以外的**查询参数**。

而 `redact_url()` 只处理 `user:pass@` 形态，**查询参数一个都没脱**。实测一行日志：

    已拦截 https://example.invalid/x?api_key=sk-QUERY-LEAK-9988: robots.txt 不允许 ...

点下去就是一个真密钥。文本 formatter 与 JSON formatter **两条都漏**。

## 修法

新增 `security.redaction.redact_log_text()`：在 `redact_url()` 之上多一层
「敏感名的查询参数值 → `<redacted>`」，两个 formatter 都改用它。

★ **不把它并进 `redact_url`**：那会让所有调用方（存储、交付物、签名、
审计）一并改变语义 —— 那是一次范围外的行为变更。
这一层只属于「面向用户的日志文本」。

名名取舍与 `security.egress._SENSITIVE_QUERY` 一致（那份管审计 URL，这份管日志文本）。

## 守卫（含反向断言）

- `?api_key=xxx` / `?token=xxx` / `?password=xxx` ⇒ 值必须被遮；
- **反向对照**：`?page=2` 这类普通参数必须**原样保留**（不能一刀切成 `?[REDACTED]`）；
- **反向对照**：不含 URL 的文本原样返回；
- 两个 formatter（text / json）都必须生效。
"""

from __future__ import annotations

import logging

from omnicrawler.core.logging_utils import JsonFormatter, _text_formatter
from omnicrawler.security.redaction import redact_log_text

_SECRET = "sk-QUERY-LEAK-9988"


def _record(message: str) -> logging.LogRecord:
    return logging.LogRecord(
        name="omnicrawler.test", level=logging.WARNING, pathname=__file__,
        lineno=1, msg=message, args=(), exc_info=None,
    )


def test_sensitive_query_value_is_redacted() -> None:
    """★ 核心：`?api_key=...` 的值不得出现在日志里。"""
    text = redact_log_text(f"blocked https://example.invalid/x?api_key={_SECRET}")
    assert _SECRET not in text, text
    assert "api_key=<redacted>" in text


def test_plain_query_parameters_survive() -> None:
    """★ 反向对照：普通参数不能被一刀切掉 —— 它们是排查靠的东西。"""
    text = redact_log_text("https://example.invalid/x?page=2&sort=asc")
    assert "page=2" in text
    assert "sort=asc" in text


def test_text_without_url_is_untouched() -> None:
    """反向对照：不含 URL 的文本原样返回。"""
    plain = "任务已完成，共 12 条记录"
    assert redact_log_text(plain) == plain


def test_url_credentials_still_redacted() -> None:
    """既有行为不能丢：`user:pass@host` 照旧脱敏。"""
    text = redact_log_text("https://alice:pw123@h/x")
    assert "pw123" not in text
    assert "alice" in text


def test_text_formatter_applies_it() -> None:
    """★ 装配守卫：文本 formatter 必须真的用上它。"""
    out = _text_formatter().format(_record(f"?api_key={_SECRET}"))
    assert _SECRET not in out, out


def test_json_formatter_applies_it() -> None:
    """★ 装配守卫：JSON formatter 同样。"""
    out = JsonFormatter().format(_record(f"?api_key={_SECRET}"))
    assert _SECRET not in out, out


def test_secret_value_in_the_middle_of_a_sentence() -> None:
    """真实形态：日志里 URL 往往夹在一句话当中，不是独立一行。"""
    message = f"已拦截 https://example.invalid/x?api_key={_SECRET}: robots.txt 不允许"
    out = redact_log_text(message)
    assert _SECRET not in out
    assert "robots.txt 不允许" in out


def test_json_formatter_redacts_the_url_field_too() -> None:
    r"""★★ JSON 日志的 `url` / `site` 字段也必须遮查询参数凭据。

    实测曾经的漏洞：

        JsonFormatter 的 `message` 字段 -> 走 `_redact()`（遮查询参数）
        JsonFormatter 的 `url` / `site`   -> 写死 `redact_url()`（**不遮**）

    于是同一份 JSON 里两个字段的脱敏强度不一样 —— 那是最难查的一种漏洞。
    """
    record = _record("拓展失败")
    record.url = "https://example.invalid/x?api_key=sk-FIELD-LEAK-1"
    record.site = "https://example.invalid/y?token=sk-FIELD-LEAK-2"
    payload = JsonFormatter().format(record)
    assert "sk-FIELD-LEAK-1" not in payload, payload[:400]
    assert "sk-FIELD-LEAK-2" not in payload, payload[:400]
    assert "api_key=<redacted>" in payload
    assert "token=<redacted>" in payload


def test_json_formatter_keeps_harmless_fields_readable() -> None:
    """★ 反向对照：主机与普通参数必须保留，否则日志不可用。"""
    record = _record("ok")
    record.url = "https://example.invalid/x?page=2"
    payload = JsonFormatter().format(record)
    assert "example.invalid" in payload
    assert "page=2" in payload
