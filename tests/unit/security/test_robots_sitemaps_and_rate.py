"""robots.txt 里的 `Sitemap:` / `Request-rate` 必须被读取并留痕。

## 实测的缺陷

标准库**已经解析**了它们（`robotparser.py` 里的 `self.sitemaps` / `entry.req_rate`），
但全仓 `site_maps` / `request_rate` 命中 **0** ⇒ 只在 robots.txt 里声明 sitemap 的站点
（大量中小站、WordPress 默认）**一条 URL 都发现不了**，且没有任何诊断线索。

## 判据

1. `sitemaps_for` 返回站点声明的地址（标准库与行扫描**合并去重**）；
2. **只读缓存、不额外发请求**（与 `crawl_delay_for` 同一纪律）；
3. 没声明 ⇒ 空元组（不是 `None`，调用侧无需 `or []`）；
4. `Request-rate` **只记录与提示**，不改变抓取节奏（与 `Crawl-delay` 语义重叠，
   擅自取其一会让"为什么变慢"无法解释）；
5. 声明必须**落审计事件**（append-only），否则"我们看到了"无从核对。
"""

from __future__ import annotations

import json
import urllib.robotparser
from pathlib import Path

import pytest

from omnicrawler.core.config import DEFAULTS, AppConfig
from omnicrawler.security.policy import RobotsPolicy

ORIGIN = "https://site.test"


def _policy(tmp_path: Path, **http: object) -> RobotsPolicy:
    raw = {
        "project": {"name": "sitemaps", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": [f"{ORIGIN}/"]},
        "http": {**DEFAULTS["http"], "respect_robots": True, **http},
    }
    return RobotsPolicy(AppConfig(tmp_path / "task.yaml", tmp_path, raw, tmp_path / "work"))


def _record(policy: RobotsPolicy, body: str, origin: str = ORIGIN) -> None:
    """按**生产路径**登记全部声明（`_load` 里就是这三步 + 审计）。"""
    parser = urllib.robotparser.RobotFileParser(f"{origin}/robots.txt")
    parser.parse(body.splitlines())
    policy._record_crawl_delay(origin, parser, body)
    policy._record_sitemaps(origin, parser, body)
    policy._record_request_rate(origin, parser, body)


# ── Sitemap ─────────────────────────────────────────────────────────────


def test_declared_sitemap_is_readable(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    _record(policy, "User-agent: *\nDisallow: /private/\nSitemap: https://site.test/sitemap.xml\n")
    assert policy.sitemaps_for(f"{ORIGIN}/x") == ("https://site.test/sitemap.xml",)


def test_multiple_sitemaps_keep_order_and_deduplicate(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    body = (
        "Sitemap: https://site.test/sitemap.xml\n"
        "User-agent: *\n"
        "Sitemap: https://site.test/news.xml.gz\n"
        "Sitemap: https://site.test/sitemap.xml\n"
    )
    _record(policy, body)
    assert policy.sitemaps_for(f"{ORIGIN}/x") == (
        "https://site.test/sitemap.xml",
        "https://site.test/news.xml.gz",
    )


def test_sitemap_outside_any_group_is_still_read(tmp_path: Path) -> None:
    """★ `Sitemap:` 与 User-agent 无关（sitemaps.org 明确说放哪都行）。"""
    policy = _policy(tmp_path)
    _record(policy, "Sitemap: https://site.test/first.xml\nUser-agent: *\nDisallow: /\n")
    assert policy.sitemaps_for(f"{ORIGIN}/x") == ("https://site.test/first.xml",)


def test_no_sitemap_is_an_empty_tuple_not_none(tmp_path: Path) -> None:
    """★ 空元组而不是 `None`：调用侧不需要写 `or []`，也不会把空当成"出错"。"""
    policy = _policy(tmp_path)
    _record(policy, "User-agent: *\nDisallow: /private/\n")
    assert policy.sitemaps_for(f"{ORIGIN}/x") == ()


def test_sitemaps_for_never_fetches(tmp_path: Path) -> None:
    """★ 只读缓存：没加载过的 origin 不发请求、返回空元组。"""
    policy = _policy(tmp_path)
    assert policy.sitemaps_for("https://never-loaded.test/x") == ()
    assert policy.sitemaps == {}


def test_removed_sitemap_clears_the_previous_value(tmp_path: Path) -> None:
    """★ 站点撤掉声明后重验证，旧地址必须清掉（否则会一直指向失效地图）。"""
    policy = _policy(tmp_path)
    _record(policy, "Sitemap: https://site.test/sitemap.xml\n")
    assert policy.sitemaps_for(f"{ORIGIN}/x")
    _record(policy, "User-agent: *\nDisallow: /\n")
    assert policy.sitemaps_for(f"{ORIGIN}/x") == ()


def test_line_scan_recovers_what_the_library_misses(tmp_path: Path) -> None:
    """★ 行扫描兜住标准库漏掉的形态：`Sitemap:` 后带注释。"""
    policy = _policy(tmp_path)
    parser = urllib.robotparser.RobotFileParser(f"{ORIGIN}/robots.txt")
    body = "Sitemap: https://site.test/a.xml # 主地图\n"
    parser.parse(body.splitlines())
    policy._record_sitemaps(ORIGIN, parser, body)
    assert policy.sitemaps_for(f"{ORIGIN}/x") == ("https://site.test/a.xml",)


# ── Request-rate ────────────────────────────────────────────────────────


def test_request_rate_is_recorded_but_not_applied(tmp_path: Path) -> None:
    """★ 只记录：`request_rates` 有值，而 `crawl_delays` **不受影响**。"""
    policy = _policy(tmp_path)
    _record(policy, "User-agent: *\nRequest-rate: 1/10\n")
    assert policy.request_rate_for(f"{ORIGIN}/x") == (1, 10)
    assert policy.crawl_delay_for(f"{ORIGIN}/x") is None, "Request-rate 不得擅自改变节奏"


def test_malformed_request_rate_is_not_guessed(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    for declared in ("1/0", "0/10", "many/10", "1", "1/10/100"):
        _record(policy, f"User-agent: *\nRequest-rate: {declared}\n")
        assert policy.request_rate_for(f"{ORIGIN}/x") is None, declared


def test_request_rate_for_never_fetches(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    assert policy.request_rate_for("https://never-loaded.test/x") is None
    assert policy.request_rates == {}


# ── 审计留痕 ────────────────────────────────────────────────────────────


class _RecordingEgress:
    """记录 `_audit` 事件（生产用的是 `EgressBroker._audit`）。"""

    def __init__(self) -> None:
        self.events: list[dict[str, object]] = []

    def _audit(self, event: str, *, url: str = "", **details: object) -> None:
        self.events.append({"event": event, "url": url, **details})


def test_declarations_land_in_the_audit_trail(tmp_path: Path) -> None:
    """★ 声明必须落 append-only 审计 —— 否则"我们看到了"无从核对。"""
    policy = _policy(tmp_path)
    egress = _RecordingEgress()
    policy._egress = egress
    _record(policy, "User-agent: *\nCrawl-delay: 0.5\nSitemap: https://site.test/s.xml\nRequest-rate: 1/10\n")
    policy._audit_declarations(ORIGIN)

    assert len(egress.events) == 1
    event = egress.events[0]
    assert event["event"] == "robots_declarations"
    assert event["url"] == f"{ORIGIN}/robots.txt"
    assert event["sitemaps"] == ["https://site.test/s.xml"]
    assert event["request_rate"] == [1, 10]
    assert event["crawl_delay"] == pytest.approx(0.5)


def test_audit_event_is_json_serialisable(tmp_path: Path) -> None:
    """★ 审计行必须能写进 JSONL（否则 `egress_audit_report` 读到的是坏行）。"""
    policy = _policy(tmp_path)
    egress = _RecordingEgress()
    policy._egress = egress
    _record(policy, "Sitemap: https://site.test/s.xml\n")
    policy._audit_declarations(ORIGIN)
    json.dumps(egress.events[0], ensure_ascii=False)


def test_audit_failure_never_blocks_robots_decisions(tmp_path: Path) -> None:
    """★ 审计写入失败**不得**反向阻断 robots 判定（与既有 `robots_issue` 同一取舍）。"""

    class _Broken:
        def _audit(self, *_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

    policy = _policy(tmp_path)
    policy._egress = _Broken()
    policy._audit_declarations(ORIGIN)  # 不抛异常即通过


def test_no_egress_means_no_audit_crash(tmp_path: Path) -> None:
    policy = _policy(tmp_path)
    policy._egress = None
    policy._audit_declarations(ORIGIN)
