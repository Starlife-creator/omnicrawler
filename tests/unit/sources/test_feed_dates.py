"""RSS/Atom 条目的发布时间必须被读取（与 sitemap 的 `lastmod` 同一语义）。

## 为什么

feed 是按条列出的"新内容流"。`crawl.max_pages` 截断时，此前抓的是
**文档顺序的前 N 条** —— 对按期倒序的 feed 通常没问题，但不少 feed 是按创建时间
或人工编排，用户拿到的是"最老的一批"，而且**没有任何读数能说明这一点**。

## 判据

* `pubDate`（RSS）/ `published` / `updated`（Atom）都读，取**第一个非空**；
* Atom 的 `<link>` 是属性式（`href`），RSS 是文本式 —— 两种都要认；
* 写进 `meta["sitemap_lastmod"]`（**与 sitemap 同名**：语义相同，两个键会让
  增量与诊断各写一份判断）；
* 没有日期就**不写这个键**（不塞空串）。
"""

from __future__ import annotations

from pathlib import Path

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.sources.sources import GenericSource


def _source(tmp_path: Path) -> GenericSource:
    value = {
        "project": {"name": "feed-dates", "workspace": str(tmp_path / "ws")},
        "source": {"kind": "feed", "seeds": ["https://site.test/feed.xml"]},
        "http": {"resolve_dns": False, "respect_robots": False},
    }
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    return GenericSource(load_config(path))


def _discover(tmp_path: Path, body: bytes) -> list[CrawlRequest]:
    result = FetchResult(
        CrawlRequest("https://site.test/feed.xml", meta={"root_url": "https://site.test/feed.xml"}),
        "https://site.test/feed.xml", 200, {"content-type": "application/rss+xml"}, body, 0.05,
    )
    return _source(tmp_path).discover(result)


RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Old</title><link>https://site.test/old</link>
      <pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
<item><title>New</title><link>https://site.test/new</link>
      <pubDate>Thu, 04 Dec 2026 00:00:00 GMT</pubDate></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>A</title><link rel="alternate" href="https://site.test/a"/>
       <updated>2026-12-01T10:00:00Z</updated></entry>
</feed>"""


def test_rss_pubdate_is_recorded(tmp_path: Path) -> None:
    requests = _discover(tmp_path, RSS)
    by_url = {item.url: item for item in requests}
    assert by_url["https://site.test/old"].meta["sitemap_lastmod"] == "Mon, 01 Jan 2024 00:00:00 GMT"
    assert by_url["https://site.test/new"].meta["sitemap_lastmod"] == "Thu, 04 Dec 2026 00:00:00 GMT"


def test_atom_link_href_and_updated(tmp_path: Path) -> None:
    """★ Atom 的 `<link>` 是属性式；只认文本式会**一条都发现不了**。"""
    requests = _discover(tmp_path, ATOM)
    assert [item.url for item in requests] == ["https://site.test/a"]
    assert requests[0].meta["sitemap_lastmod"] == "2026-12-01T10:00:00Z"


def test_item_without_date_has_no_key(tmp_path: Path) -> None:
    body = b"""<?xml version="1.0"?><rss version="2.0"><channel>
    <item><link>https://site.test/x</link></item></channel></rss>"""
    requests = _discover(tmp_path, body)
    assert [item.url for item in requests] == ["https://site.test/x"]
    assert "sitemap_lastmod" not in requests[0].meta, "没有日期时不该写这个键"


def test_atom_multiple_links_prefer_alternate(tmp_path: Path) -> None:
    body = b"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
    <entry><link rel="self" href="https://site.test/self"/>
           <link rel="alternate" href="https://site.test/page"/></entry></feed>"""
    requests = _discover(tmp_path, body)
    assert [item.url for item in requests] == ["https://site.test/page"]
