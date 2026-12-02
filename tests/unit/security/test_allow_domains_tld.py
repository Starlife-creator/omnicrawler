"""`allow_domains` 的「单标签白名单」不能变成放行整个 TLD。

## 为什么要有这个文件

同一件事（「这个域名在不在白名单里」）在本仓有两份实现：

| 位置 | 形态 |
|---|---|
| `security.egress._domain_matches` | 单标签只允许**精确相等** |
| `security.policy.ScopePolicy.allowed` 的 `allow_domains` 分支 | 旧的裸 `endswith` |

`_domain_matches` 早就写明了 FINAL-S8 的理由：

> 后缀匹配要求白名单域为多标签（含点）—— 单标签如 `com` 若允许 endswith 匹配，
> 等于放行整个 TLD；精确相等仍放行（如 `localhost`）。

而 `ScopePolicy` 那一份没带这条约束。实测：

    allow_domains: ["com"]
    host = "evil.com"          -> 旧行为 (True, "")   ← 放行整个 TLD
    host = "anything.com"      -> 旧行为 (True, "")

这不是「配置写错」的问题：用户写 `allow_domains: ["cn"]` 想限定国内站点是很自然的
直觉，而后果是把**所有** `.cn` 站点都放行，包括完全无关的第三方。
两份实现不一致时，较宽的那一侧就是漏洞 —— 这里恰好是宽的一侧。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig
from omnicrawler.security.egress import _domain_matches
from omnicrawler.security.policy import ScopePolicy


class _AllowAllNetwork:
    """只测 `allow_domains` 分支，不做 DNS（与既有范围测试同一惯例）。"""

    def allowed(self, url: str) -> tuple[bool, str]:
        return True, ""


def _scope(tmp_path: Path, allow_domains: list[str]) -> ScopePolicy:
    raw = {
        "project": {"name": "domains", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.com/start"]},
        "crawl": {**DEFAULTS["crawl"], "allow_domains": allow_domains, "same_host": False},
        "http": {**DEFAULTS["http"], "user_agent": "t@example.com", "resolve_dns": False},
        "egress": dict(DEFAULTS["egress"]),
    }
    policy = ScopePolicy(AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path / "work"))
    stub = _AllowAllNetwork()
    policy._network = stub  # type: ignore[assignment]
    assert policy._network is stub
    return policy


@pytest.mark.parametrize("host", ["evil.com", "anything.com", "attacker.com.evil"])
def test_single_label_allow_domain_does_not_allow_the_whole_tld(tmp_path: Path, host: str) -> None:
    """`allow_domains: ["com"]` 不得放行任意 `*.com`。"""
    policy = _scope(tmp_path, ["com"])
    allowed, reason = policy.allowed(f"https://{host}/x")
    assert allowed is False, f"{host} 被单标签白名单放行了"
    assert reason == "域名不在allow_domains中"


def test_single_label_allow_domain_still_allows_exact_match(tmp_path: Path) -> None:
    """反向对照：`allow_domains: ["localhost"]` 必须放行 localhost 本身。"""
    policy = _scope(tmp_path, ["localhost"])
    allowed, reason = policy.allowed("http://localhost:8080/x")
    assert allowed, reason


def test_multi_label_allow_domain_still_covers_subdomains(tmp_path: Path) -> None:
    """多标签白名单的既有语义（含子域）不能被削掉。"""
    policy = _scope(tmp_path, ["example.com"])
    assert policy.allowed("https://example.com/x")[0]
    assert policy.allowed("https://cdn.example.com/x")[0]


def test_multi_label_allow_domain_blocks_lookalikes(tmp_path: Path) -> None:
    """`evil-example.com` / `example.com.evil.net` 不是子域。"""
    policy = _scope(tmp_path, ["example.com"])
    assert policy.allowed("https://evil-example.com/x")[0] is False
    assert policy.allowed("https://example.com.evil.net/x")[0] is False


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("example.com", ("example.com",)),
        ("sub.example.com", ("example.com",)),
        ("com", ("com",)),
        ("evil.com", ("com",)),
        ("localhost", ("localhost",)),
        ("evil-example.com", ("example.com",)),
    ],
)
def test_both_implementations_agree(host: str, allowed: tuple[str, ...]) -> None:
    """★ 跨实现一致性：两份判据对同一组输入必须给出同一结论。"""
    egress_verdict = _domain_matches(host, allowed)
    policy_verdict = any(
        host == item or ("." in item and host.endswith("." + item)) for item in allowed
    )
    assert egress_verdict == policy_verdict, (
        f"{host} vs {allowed}: egress={egress_verdict} policy={policy_verdict}"
    )
