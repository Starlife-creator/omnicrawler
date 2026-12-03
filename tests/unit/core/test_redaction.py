"""P9-A1：URL 凭据脱敏闭环（B05-024 + B08-007 + redact_url 工具）。"""

from __future__ import annotations

import logging

from omnicrawler.core.logging_utils import JsonFormatter
from omnicrawler.security.redaction import redact_url
from omnicrawler.services.research_package import _redact

# ── redact_url 工具 ───────────────────────────────────────────────


def test_redact_url_strips_credentials() -> None:
    assert redact_url("postgres://user:pass@db") == "postgres://user:<redacted>@db"
    assert redact_url("https://u:p@example.org/p") == "https://u:<redacted>@example.org/p"


def test_redact_url_keeps_plain_url() -> None:
    assert redact_url("https://example.org/page") == "https://example.org/page"


def test_redact_url_non_string_passthrough() -> None:
    assert redact_url("") == ""


# ── research_package（B08-007）───────────────────────────────────


def test_redact_nonstandard_connection_key() -> None:
    """db_url/dsn/conn 等非标准键整体隐藏（连接串可能内嵌凭据）。"""
    result = _redact({"db_url": "postgres://u:p@h/db"})
    assert result["db_url"].startswith("<redacted")
    result = _redact({"dsn": "oracle://user:pass@host:1521/sid"})
    assert result["dsn"].startswith("<redacted")


def test_redact_plain_url_key_keeps_info_but_hides_credentials() -> None:
    """普通 url 键保留信息，仅隐藏内嵌凭据。"""
    result = _redact({"url": "https://u:p@example.org/page"})
    assert result["url"] == "https://u:<redacted>@example.org/page"


def test_redact_traditional_sensitive_key() -> None:
    result = _redact({"password": "plain-secret"})
    assert result["password"].startswith("<redacted")


# ── logging_utils（B05-024）──────────────────────────────────────


def _record(message: str, **attrs) -> logging.LogRecord:
    rec = logging.LogRecord("t", logging.INFO, "mod", 1, message, (), None)
    for name, value in attrs.items():
        setattr(rec, name, value)
    return rec


def test_json_formatter_redacts_url_credentials_in_message() -> None:
    rec = _record("connect %s", args=("https://u:p@h/",))
    out = JsonFormatter().format(rec)
    assert "u:p@" not in out
    assert "<redacted>" in out


def test_json_formatter_redacts_url_and_site_attributes() -> None:
    rec = _record("fetched")
    rec.url = "https://u:p@h/x"
    rec.site = "https://s:p@h/"
    out = JsonFormatter().format(rec)
    assert "u:p@" not in out and "s:p@" not in out
    assert out.count("<redacted>") == 2


def test_json_formatter_keeps_plain_message() -> None:
    rec = _record("all good")
    out = JsonFormatter().format(rec)
    assert "all good" in out
    assert "<redacted>" not in out


def test_redact_plain_url_key_masks_query_parameter_secrets() -> None:
    r"""★★ 查询参数里的凭据也要遮 —— 研究包默认就是要分享出去的。

    实测曾经的漏洞：

        source.seeds[0] = "https://example.com/x?api_key=tok_RP_LEAK"
        旧 -> config.redacted.yaml 里原样带 tok_RP_LEAK

    原因：用的是 `redact_url`，它只管 `user:pass@host`。
    """
    result = _redact({"url": "https://example.com/x?api_key=tok_RP_LEAK&page=2"})
    assert "tok_RP_LEAK" not in result["url"], result["url"]
    # ★ 反向对照：普通参数与主机必须保留
    assert "page=2" in result["url"]
    assert "example.com" in result["url"]


def test_redact_nested_seed_list_masks_query_secrets() -> None:
    """★ 真实形态：密钥藏在 `source.seeds[]` 的字符串里（键名不含敏感词）。"""
    result = _redact({"source": {"seeds": ["https://example.com/a?token=tok_NESTED_9"]}})
    text = str(result)
    assert "tok_NESTED_9" not in text, text


def test_hyphenated_credential_keys_are_redacted() -> None:
    r"""★ 真实 HTTP 头名是**连字符**的；敏感词表若只写下划线就命中不了。

    实测：`{"access-key": "sk-3"}` 在研究包里**原样存留**。
    """
    for key in ("access-key", "x-api-key", "api-key", "client-secret"):
        result = _redact({key: "sk-3"})
        assert result[key].startswith("<redacted"), f"{key} 没被遮：{result[key]}"


def test_plain_key_names_are_not_over_redacted() -> None:
    """★ 反向对照：不敏感的键（`seeds` / `page_count`）不能被一刀切。"""
    result = _redact({"seeds": ["https://example.com/"], "page_count": 10})
    assert result["seeds"] == ["https://example.com/"]
    assert result["page_count"] == 10
