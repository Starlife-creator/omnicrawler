"""页面声明的 `<link rel="canonical">` 要被记录下来（用于诊断与后续去重）。

## 为什么

同一篇内容在真实站点上常有多条入口：`/news/123`、`/news/123/`、`/m/news/123`、`/amp/...`。
站点用 `rel="canonical"` 声明「哪一条才是正式的」。

此前本仓**完全不读它** —— 于是用户看到「抓了 50 页、结果一半重复」时，
既不知道站点已经声明了规范地址，也没有任何读数能证明这一点。

## 判据

本组只钉**读取与记录**，不钉「改写 frontier」：
改写会让「抓到的 URL」与「用户给的 URL」对不上，而断点恢复依赖后者。
诊断面（`result.meta["declared_canonical"]`）足够回答"站点怎么说的"。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.extraction.html_tools import canonical_link, parse_html
from omnicrawler.sources.sources import GenericSource


def _source(tmp_path: Path) -> GenericSource:
    value = {
        "project": {"name": "canonical", "workspace": str(tmp_path / "ws")},
        "source": {"kind": "crawl", "seeds": ["https://site.test/"]},
        "http": {"resolve_dns": False, "respect_robots": False},
    }
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    return GenericSource(load_config(path))


@pytest.mark.parametrize(
    "markup,expected",
    [
        ('<link rel="canonical" href="https://s.test/news/1">', "https://s.test/news/1"),
        ('<link rel="canonical" href="/news/1">', "/news/1"),
        # rel 多值写法也要认
        ('<link rel="canonical alternate" href="https://s.test/a">', "https://s.test/a"),
        # ★ 没有声明就是空串 —— 不拿 og:url 顶替（语义不同）
        ('<meta property="og:url" content="https://s.test/a">', ""),
        ("<p>nothing</p>", ""),
    ],
)
def test_canonical_link_extraction(markup: str, expected: str) -> None:
    assert canonical_link(parse_html(f"<html><head>{markup}</head></html>".encode())) == expected


def test_broken_declaration_does_not_hide_the_good_one() -> None:
    """★ 缺 href 的坏声明要跳过，不能把后面那条有效声明一起丢掉。"""
    html = (
        '<link rel="canonical">'
        '<link rel="canonical" href="https://s.test/2">'
    )
    assert canonical_link(parse_html(f"<html><head>{html}</head></html>".encode())) == "https://s.test/2"


def test_discover_records_declared_canonical(tmp_path: Path) -> None:
    """装配层：`discover()` 必须把它写进 `result.meta`（诊断要读得到）。"""
    source = _source(tmp_path)
    body = (
        b'<html><head><link rel="canonical" href="https://site.test/news/123"></head>'
        b'<body><a href="/a">a</a></body></html>'
    )
    result = FetchResult(
        CrawlRequest("https://site.test/m/news/123?utm_source=x", meta={"root_url": "https://site.test/"}),
        "https://site.test/m/news/123?utm_source=x",
        200, {"content-type": "text/html"}, body, 0.05,
    )
    source.discover(result)
    assert result.meta["declared_canonical"] == "https://site.test/news/123"
    # ★ 但**不改写**结果：抓到的 URL 仍然是用户给的入口
    assert result.final_url.endswith("?utm_source=x")


def test_no_declaration_leaves_meta_untouched(tmp_path: Path) -> None:
    source = _source(tmp_path)
    result = FetchResult(
        CrawlRequest("https://site.test/p", meta={"root_url": "https://site.test/"}),
        "https://site.test/p", 200, {"content-type": "text/html"},
        b"<html><body><a href='/a'>a</a></body></html>", 0.05,
    )
    source.discover(result)
    assert "declared_canonical" not in result.meta


# ── ★ 2026-12-04：只测量"声明的 canonical 与自身 URL 不一致"，不改抓取 ──


def test_canonical_mismatch_is_counted(tmp_path: Path) -> None:
    """移动版/AMP 页声明桌面版为 canonical ⇒ 记一次不一致。

    ★ 这一步**只测量**。接 canonical 去重会破坏指纹与断点恢复
    （`CrawlRequest.fingerprint` 用 self.url，frontier 存的也是它），
    所以先要有命中率数据，再决定要不要按 alias 形态接线。
    """
    source = _source(tmp_path)
    body = (
        b'<html><head><link rel="canonical" href="https://site.test/p2"></head>'
        b'<body><a href="/a">a</a></body></html>'
    )
    result = FetchResult(
        CrawlRequest("https://site.test/m/p2", meta={"root_url": "https://site.test/"}),
        "https://site.test/m/p2", 200, {"content-type": "text/html"}, body, 0.05,
    )
    source.discover(result)
    assert result.meta.get("canonical_mismatch") is True
    assert source._canonical_mismatch_seen == 1


def test_canonical_equal_to_self_is_not_counted(tmp_path: Path) -> None:
    """★ 反向对照：声明与自身相同（含相对写法解析后相同）⇒ **不**计数。"""
    source = _source(tmp_path)
    for url, canonical in (
        ("https://site.test/p1", "https://site.test/p1"),
        ("https://site.test/p3", "/p3"),
    ):
        body = f'<html><head><link rel="canonical" href="{canonical}"></head></html>'.encode()
        result = FetchResult(
            CrawlRequest(url, meta={"root_url": "https://site.test/"}),
            url, 200, {"content-type": "text/html"}, body, 0.05,
        )
        source.discover(result)
        assert "canonical_mismatch" not in result.meta, f"{url} 不该被计为不一致"
    assert source._canonical_mismatch_seen == 0


def test_measurement_does_not_change_fetch_behaviour(tmp_path: Path) -> None:
    """★★ 判据：测量**不得**改变实际抓取 —— 链接集合与修前逐字一致。"""
    source = _source(tmp_path)
    body = (
        b'<html><head><link rel="canonical" href="https://site.test/other"></head>'
        b'<body><a href="/a">a</a><a href="/b">b</a></body></html>'
    )
    result = FetchResult(
        CrawlRequest("https://site.test/p", meta={"root_url": "https://site.test/"}),
        "https://site.test/p", 200, {"content-type": "text/html"}, body, 0.05,
    )
    children = source.discover(result)
    assert [item.url for item in children] == ["https://site.test/a", "https://site.test/b"], (
        "测量不得过滤/改写链接"
    )
