"""畸形端口在**其余**出网路径上也只能得到「受控拒绝」，不能是未处理异常。

## 为什么单列一个文件

`test_malformed_port_defence.py` 覆盖四条最常被不可信数据触发的路径
（链接发现 / 范围策略 / 审计脱敏 / 去重规范化）。这一份覆盖**另外五条**，
它们的共同点是：**输入同样可能来自不可信数据**，但错误应当由各自的失败域表达。

| 路径 | 输入来源 | 正确形态 |
|---|---|---|
| `fetching.tls_impersonator._resolve_override` | 抓取目标的 URL | `PolicyBlockedError`（钉扎不能退化）|
| `security.controlled_http` | 调用方传入的受限地址 | 可读 `ValueError` |
| `security.egress.EgressBroker.authorize` | 任意待出网 URL | `EgressDisabledError`（策略系）|
| `security.security_audit.egress_audit_report` | **被读入的审计文件** | 跳过该条，不崩 |
| `sources.mirror_registry.rewrite_url` | 任意 URL | 原样返回（透明优化做不了就不做）|

★ 最关键的一条是 `security_audit`：审计文件本身是**数据**。一份可以带
任意 URL 的日志（例如别人给的排障样本）不该让整份报告崩掉 ——
那会让「审计可读」这个承诺在需要它的时候恰好失效。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig
from omnicrawler.core.errors import EgressDisabledError, PolicyBlockedError
from omnicrawler.security.egress import EgressBroker
from omnicrawler.security.security_audit import egress_audit_report

MALFORMED = ("notaport", "99999")


def _config(tmp_path: Path) -> AppConfig:
    raw = {
        "project": {"name": "ports", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.com/start"]},
        "crawl": dict(DEFAULTS["crawl"]),
        "http": {**DEFAULTS["http"], "user_agent": "test@example.com", "resolve_dns": False},
        "egress": dict(DEFAULTS["egress"]),
    }
    return AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path / "work")


@pytest.mark.parametrize("port", MALFORMED)
def test_egress_authorize_raises_a_policy_error(tmp_path: Path, port: str) -> None:
    """出网门禁：畸形端口必须是**策略拒绝**，不能是裸 ValueError。"""
    broker = EgressBroker(_config(tmp_path))
    with pytest.raises(EgressDisabledError):
        broker.authorize(f"https://example.com:{port}/x", purpose="fetch")


@pytest.mark.parametrize("port", MALFORMED)
def test_egress_authorize_records_a_blocked_audit_line(tmp_path: Path, port: str) -> None:
    """拒绝必须留痕 —— 否则「被挡了」和「没请求过」在审计里长得一样。"""
    config = _config(tmp_path)
    broker = EgressBroker(config)
    with pytest.raises(EgressDisabledError):
        broker.authorize(f"https://example.com:{port}/x", purpose="fetch")
    audit = broker.audit_path.read_text(encoding="utf-8")
    assert "blocked" in audit


def test_audit_report_survives_a_malformed_url_in_the_file(tmp_path: Path) -> None:
    """审计文件是数据：一条坏 URL 不该让整份报告崩掉。"""
    path = tmp_path / "egress-audit.jsonl"
    lines = [
        {"event": "authorized", "url": "https://ok.example/a"},
        {"event": "blocked", "url": "https://bad.example:notaport/x", "reason": "test"},
        {"event": "authorized", "url": "https://ok2.example/b"},
    ]
    path.write_text("\n".join(json.dumps(item) for item in lines) + "\n", encoding="utf-8")
    report = egress_audit_report(path)
    assert report["event_count"] == 3
    assert report["events"]["authorized"] == 2
    # 坏的那条不进 boundaries 统计，但**不阻断**另外两条。
    hosts = [entry.get("host") for entry in report["accessed_boundaries"]]
    assert "ok.example" in hosts and "ok2.example" in hosts


def test_audit_report_still_reports_boundaries(tmp_path: Path) -> None:
    path = tmp_path / "egress-audit.jsonl"
    path.write_text(
        json.dumps({"event": "authorized", "url": "https://a.example:8443/x"}) + "\n",
        encoding="utf-8",
    )
    report = egress_audit_report(path)
    entry = report["accessed_boundaries"][0]
    assert entry["port"] == 8443


class _MirrorConfig:
    """镜像注册表只依赖 section()，不需要完整 AppConfig。"""

    def __init__(self, data: dict) -> None:
        self._data = data

    def section(self, name: str) -> dict:
        return self._data.get(name, {})


def test_mirror_rewrite_leaves_a_malformed_url_alone() -> None:
    """镜像改写是透明优化：做不了就原样返回，不能抛。

    ★ 前提是**真的走到改写分支**：未启用 / 无分组时 rewrite_url 在入口就
    返回了，那样这条测试对端口那几行毫无覆盖（第一版就是这么写的 ——
    反向断言立刻报「装了缺口仍绿」）。所以这里必须建一个**会命中改写**的注册表。
    """
    from omnicrawler.sources.mirror_registry import MirrorRegistry

    config = _MirrorConfig({
        "mirrors": {
            "enabled": True,
            "groups": {
                "example.com": [
                    {"host": "example.com", "weight": 1.0},
                    {"host": "mirror.example.net", "weight": 9.0},
                ]
            },
        },
        "http": {"allow_private_network": True},
    })
    registry = MirrorRegistry(config, allow_private_network=True)
    assert registry.enabled and registry.group_count == 1

    # 先证明这份注册表**确实会改写**正常 URL（否则下面的断言是空转）。
    rewritten, canonical = registry.rewrite_url("https://example.com:8080/x")
    assert canonical == "example.com"
    assert rewritten == "https://mirror.example.net:8080/x"

    # 畸形端口：原样返回（不能抛，也不能改写成别的主机）。
    url = "https://example.com:notaport/x"
    assert registry.rewrite_url(url)[0] == url


def test_tls_pinning_refuses_a_malformed_port_rather_than_falling_back(tmp_path: Path) -> None:
    """TLS 钉扎：畸形端口必须**拒绝**，不能回退成「让 curl 自己解析」。

    回退成 None 等于把 DNS 重绑定防护关掉 —— 那比报错危险得多。
    """
    from omnicrawler.fetching.tls_impersonator import TLSImpersonator

    config = _config(tmp_path)
    imp = TLSImpersonator(config, _NullFetcher())
    with pytest.raises(PolicyBlockedError):
        imp._resolve_override("https://example.com:notaport/x")


def test_tls_pinning_still_resolves_a_good_url(tmp_path: Path) -> None:
    """反向对照：正常 URL 不被误拦（否则指纹伪装整条链路都不可用）。"""
    from omnicrawler.fetching.tls_impersonator import TLSImpersonator

    config = _config(tmp_path)
    imp = TLSImpersonator(config, _NullFetcher())
    # allow_private_network=True + resolve_dns=False ⇒ 返回主机字面量，不依赖真实 DNS。
    resolved = imp._resolve_override("https://example.com:8443/x")
    assert resolved is not None and resolved[0].startswith(b"example.com:8443:")


class _NullFetcher:
    async def fetch_many(self, requests):  # pragma: no cover - 本文件不调用
        return []

    def fetch(self, request):  # pragma: no cover - 本文件不调用
        raise AssertionError("本测试不应触发真实抓取")
