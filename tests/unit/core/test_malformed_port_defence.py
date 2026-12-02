"""畸形端口不得让**每一条**出网判定路径崩掉。

## 为什么要有这个文件

URL 来自**不可信页面**（`<a href="http://evil.example:notaport/x">`），也来自用户
手写的种子/API 游标。`urllib.parse.SplitResult.port` 对这类值**抛 ValueError**，
而不是返回 None：

    >>> urlsplit("https://h:bad/p").port
    ValueError: Port could not be cast to integer value as 'bad'
    >>> urlsplit("https://h:99999/p").port
    ValueError: Port out of range 0-65535

四条独立路径此前都直接读 `.port`，于是同一份畸形链接会分别造成：

1. `core.utils.canonicalize_url` —— 链接发现中断；
   `pipeline/_extract._enqueue_discovered` 把任何异常包成 `ExtractionError`，
   于是**这一页被判失败**（整轮 run 可能因此「无页面交付」）。
2. `security.policy.NetworkTargetPolicy.allowed` —— 出网策略门禁抛 ValueError，
   而调用方只在返回 `(False, 原因)` 时才给可读诊断，异常则**绕过**整套策略判定。
3. `security.egress.redact_url_for_audit` —— 审计写入的前置步骤抛异常，
   而审计负责记录**每一次**出网决策 ⇒ 一次普通请求变成未捕获异常。
4. `quality.dupe_filter.canonical_url` —— 去重规范化中断。

判据统一为：**畸形端口 = 该 URL 不能用**，以各函数既有的「不可用」形态表达
（`None` / `(False, 原因)` / 原样返回），而不是抛异常。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig
from omnicrawler.core.utils import canonicalize_url
from omnicrawler.quality.dupe_filter import canonical_url
from omnicrawler.security.egress import redact_url_for_audit
from omnicrawler.security.policy import NetworkTargetPolicy

#: 三类畸形端口：非数字、超出 0–65535、负数。
MALFORMED_PORTS = ("notaport", "99999", "-1")


def _config(tmp_path: Path) -> AppConfig:
    raw = {
        "project": {"name": "port", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.com/start"]},
        "crawl": dict(DEFAULTS["crawl"]),
        # resolve_dns=False：本文件只测端口形式，不做 DNS（与 egress 单测同一惯例）。
        "http": {**DEFAULTS["http"], "user_agent": "test@example.com", "resolve_dns": False},
        "egress": dict(DEFAULTS["egress"]),
    }
    return AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path / "work")


@pytest.mark.parametrize("port", MALFORMED_PORTS)
def test_canonicalize_url_returns_none(port: str) -> None:
    """链接发现：畸形端口的链接判为不可用，不能抛。"""
    assert canonicalize_url("https://site.example/list", f"http://evil.example:{port}/x") is None


def test_canonicalize_url_still_works_for_good_links() -> None:
    """反向对照：正常链接与正常端口的处理不能被削掉。"""
    assert canonicalize_url("https://site.example/list", "/page/2") == "https://site.example/page/2"
    assert canonicalize_url("https://site.example/", "http://h:8080/x") == "http://h:8080/x"


@pytest.mark.parametrize("port", MALFORMED_PORTS)
def test_network_policy_returns_a_reason_instead_of_raising(tmp_path: Path, port: str) -> None:
    """出网策略：畸形端口是「不允许」，必须带原因返回 False。"""
    policy = NetworkTargetPolicy(_config(tmp_path))
    allowed, reason = policy.allowed(f"https://example.com:{port}/x")
    assert allowed is False
    assert reason, "拒绝必须带可读原因 —— 否则调用方无从解释"


def test_network_policy_still_allows_a_good_target(tmp_path: Path) -> None:
    policy = NetworkTargetPolicy(_config(tmp_path))
    assert policy.allowed("https://example.com/x") == (True, "")


@pytest.mark.parametrize("port", MALFORMED_PORTS)
def test_audit_redaction_never_raises(port: str) -> None:
    """审计链：脱敏绝不能抛 —— 它挡在每一次出网决策的记录前面。"""
    out = redact_url_for_audit(f"https://h:{port}/p?token=v")
    # 主机与路径仍要保留（定位来源需要它们），只有无法解析的端口被丢掉。
    assert out.startswith("https://h/") or out.startswith("https://h:"), out
    assert "token" in out
    assert "v" not in out.split("token=")[-1], "敏感参数值仍未被遮住：" + out


def test_audit_redaction_keeps_a_valid_port() -> None:
    out = redact_url_for_audit("https://user:secret@example.com:8443/p?token=v")
    assert out == "https://example.com:8443/p?token=%2A%2A%2A"


@pytest.mark.parametrize("port", MALFORMED_PORTS)
def test_dupe_filter_returns_the_url_untouched(port: str) -> None:
    """去重规范化：无法规范化的 URL 原样返回（与「非 http(s)」同一形态）。"""
    url = f"https://example.com:{port}/a#frag"
    assert canonical_url(url) == url


def test_dupe_filter_still_strips_fragments() -> None:
    assert canonical_url("https://example.com/a#x") == "https://example.com/a"
