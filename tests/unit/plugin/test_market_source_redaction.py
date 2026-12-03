"""市场源 URL 带凭据时，失败报告不得把凭据送出去。

## 为什么

`aggregate_catalogs()` 会为**每个**市场源写一条 `source_report`（含 `url`）。
而私有镜像的地址很常长这样：

    https://user:token@mirror.internal/catalog.json

这份报告会经**三条路径**出去：

1. 界面上的「哪些源失败」（`failed_sources()` → 弹窗）；
2. `MarketAggregationError.sources`（异常体里的字段）；
3. `--json` 的 stdout。

实测（本轮）：带凭据的源失败时，URL 原样出现在 `sources` 里。

## 修法

四个报告点统一改走 `_report()`，它对 `url` 过 `security.redaction.redact_url`（与日志、
导出交付物同一个函数）。一处定义、四处共用 —— 不再靠「四个 append 都记得脱敏」。

## 守卫

- 失败源的 `url` 不得含口令；
- **反向对照**：不带凭据的 URL 原样保留；
- **反向对照**：报告里其余字段（kind / trust / error / count）不变。
"""

from __future__ import annotations

import json
from pathlib import Path

from omnicrawler.plugins.market_client import aggregate_catalogs

_CRED = "tok_MKT789"
_URL = f"https://u:{_CRED}@127.0.0.1:1/catalog.json"


def _aggregate(tmp_path: Path, url: str) -> dict:
    return aggregate_catalogs(
        sources=[{"id": "private", "url": url, "kind": "private"}],
        cache_root=tmp_path,
        timeout=2.0,
    )


def test_failed_source_url_is_redacted(tmp_path: Path) -> None:
    """★ 核心：失败报告里的源 URL 不得带口令。"""
    result = _aggregate(tmp_path, _URL)
    text = json.dumps(result, ensure_ascii=False)
    assert _CRED not in text, f"凭据进了报告：{text[:300]}"
    report = result["sources"][0]
    # 但仍得能看出是哪个主机。
    assert "127.0.0.1" in report["url"]
    assert "<redacted>" in report["url"]


def test_report_fields_other_than_url_are_unchanged(tmp_path: Path) -> None:
    """★ 反向对照：脱敏只动 url，不能把其余字段搞变。"""
    report = _aggregate(tmp_path, _URL)["sources"][0]
    assert report["kind"] == "private"
    assert report["ok"] is False
    assert report["count"] == 0
    assert report["error"]  # fail-closed 的理由必须在
    assert set(report) == {"url", "kind", "trust", "ok", "error", "count"}


def test_plain_url_stays_verbatim(tmp_path: Path) -> None:
    """★ 反向对照：不带凭据的 URL 不能被改得看不懂。"""
    plain = "https://plain.example/catalog.json"
    report = _aggregate(tmp_path, plain)["sources"][0]
    assert report["url"] == plain


_QUERY_CRED = "tok_MKT_Q77"
_QUERY_URL = f"https://127.0.0.1:1/catalog.json?token={_QUERY_CRED}"


def test_query_parameter_credentials_are_redacted(tmp_path: Path) -> None:
    r"""★★ 查询参数里的凭据也必须遮 —— 实测曾经原样导出。

    上一版用的是 `redact_url`，它只管 `user:pass@host`。实测：

        https://mirror.example/index.json?token=tok_1
          redact_url      -> …?token=tok_1            ← 漏
          redact_log_text -> …?token=<redacted>       ← 对
    """
    result = _aggregate(tmp_path, _QUERY_URL)
    text = json.dumps(result, ensure_ascii=False)
    assert _QUERY_CRED not in text, f"查询参数凭据进了报告：{text[:300]}"
    report = result["sources"][0]
    assert "127.0.0.1" in report["url"], "主机应保留以便排查"


def test_harmless_query_parameters_survive(tmp_path: Path) -> None:
    """★ 反向对照：无密钥的参数必须保留（否则完全不可排查）。"""
    report = _aggregate(tmp_path, "https://127.0.0.1:1/catalog.json?page=2")["sources"][0]
    assert "page=2" in report["url"]
