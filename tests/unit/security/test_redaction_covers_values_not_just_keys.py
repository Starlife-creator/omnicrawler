r"""脱敏必须同时看**键名**与**值**。

## 为什么

两个常用工具只按键名判：

    utils.redact_headers()        -> 头名不敏感就原样保留
    api_discovery.redact_payload()-> key 不敏感就原样保留

而 `Referer` / `url` / `body` 这些键名**正常得不能再正常**，
值里却常带完整 URL。实测：

    {"Referer": "https://alice:tok_SURF_1@h/x?api_key=tok&sig=tok"}
      -> 原样输出

两个都用在**要落盘、要分享**的路径上：

- `redact_headers` → `state_store_queue`（写队列）、`regression_library`（写回归库）；
- `redact_payload` → `api-discover`的模板生成。

## 修法

两处都在保留原有键名判定的基础上，**对值过一遍 `redact_log_text`**。

## 守卫（含反向断言）

- `Referer` / `url` / `body` 里的凭据必须被遮；
- **反向对照**：主机与路径必须保留；
- **反向対照**：敏感**头名**仍必须整个删掉（不能退化成“只遮值”）；
- **反向对照**：敏感 **key** 仍必须整个变 `***`。
"""

from __future__ import annotations

import json

from omnicrawler.core.utils import redact_headers
from omnicrawler.extraction.api_discovery import redact_payload

_CRED = "tok_SURF_1"
_URL = f"https://alice:{_CRED}@h/x?api_key={_CRED}2&sig={_CRED}3&session_id={_CRED}4"


def test_referer_header_value_is_redacted() -> None:
    """★★ `Referer` 头名正常，但值里带完整 URL —— 必须遮。"""
    out = redact_headers({"Referer": _URL, "X-Url": _URL})
    blob = json.dumps(out, ensure_ascii=False)
    assert _CRED not in blob, blob[:300]
    # ★ 反向对照：主机与路径必须保留
    assert "h/x" in out["Referer"], out["Referer"]


def test_sensitive_header_names_still_dropped() -> None:
    """★ 反向对照：敏感头名仍必须整个删掉。"""
    out = redact_headers({"Authorization": "Bearer tok", "Cookie": "a=b", "User-Agent": "x"})
    assert "Authorization" not in out
    assert "Cookie" not in out
    assert out.get("User-Agent") == "x"


def test_payload_url_value_is_redacted() -> None:
    """★★ `url` / `body` 键名不敏感，但值里带 URL。"""
    out = redact_payload({"url": _URL, "body": f"请求 {_URL}"})
    blob = json.dumps(out, ensure_ascii=False)
    assert _CRED not in blob, blob[:300]
    assert "h/x" in out["url"], out["url"]


def test_sensitive_payload_keys_still_masked() -> None:
    """★ 反向对照：敏感 key 仍必须整个变 `***`。"""
    out = redact_payload({"token": "abc", "password": "pw", "page": 2})
    assert out["token"] == "***"
    assert out["password"] == "***"
    assert out["page"] == 2
