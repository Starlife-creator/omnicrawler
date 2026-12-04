"""sitemap 的 `<priority>` 与 `<lastmod>` 必须被读取（否则大站抓哪些页是随机的）。

## 为什么

sitemap 常有 5 万条，而 `crawl.max_pages` 只给 100 时，此前**实际抓哪些页完全由
文档顺序决定** —— 也就是"随机"。而 `priority` / `lastmod` 正是站点告诉我们
「哪些页更重要 / 更新更近」的唯一标准说法。

## 判据

* `priority` 归一到 `[0, 1]`，只影响**入队优先级**（不改变"抓不抓"）；
* `lastmod` 写进 `meta["sitemap_lastmod"]`（增量与诊断要读）；
* 两者都**容错**：缺失 / 非数字 / 越界 ⇒ 忽略该字段，不猜。

★ 与 `sitemapindex`（嵌套地图）互不影响：那个走 `<loc>` 分支，本组用例只钉 `<urlset>`。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.sources.sources import GenericSource


def _source(tmp_path: Path) -> GenericSource:
    value = {
        "project": {"name": "sitemap-hints", "workspace": str(tmp_path / "ws")},
        "source": {"kind": "sitemap", "seeds": ["https://site.test/sitemap.xml"]},
        "http": {"resolve_dns": False, "respect_robots": False},
    }
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    return GenericSource(load_config(path))


def _discover(source: GenericSource, body: bytes) -> list[CrawlRequest]:
    result = FetchResult(
        CrawlRequest("https://site.test/sitemap.xml", meta={"root_url": "https://site.test/sitemap.xml"}),
        "https://site.test/sitemap.xml", 200, {"content-type": "application/xml"}, body, 0.05,
    )
    return source.discover(result)


URLSET = b"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://site.test/a</loc><lastmod>2026-12-01</lastmod><priority>0.9</priority></url>
  <url><loc>https://site.test/b</loc><lastmod>2020-01-01</lastmod><priority>0.1</priority></url>
</urlset>"""


def test_priority_and_lastmod_are_read(tmp_path: Path) -> None:
    requests = _discover(_source(tmp_path), URLSET)
    by_url = {item.url: item for item in requests}
    assert by_url["https://site.test/a"].priority == pytest.approx(0.9)
    assert by_url["https://site.test/b"].priority == pytest.approx(0.1)
    assert by_url["https://site.test/a"].meta["sitemap_lastmod"] == "2026-12-01"
    assert by_url["https://site.test/b"].meta["sitemap_lastmod"] == "2020-01-01"


def test_priority_is_used_for_ordering(tmp_path: Path) -> None:
    """判据是「站点说更重要的先抓」—— 所以它必须落在 `CrawlRequest.priority` 上。"""
    requests = _discover(_source(tmp_path), URLSET)
    ordered = sorted(requests, key=lambda item: -item.priority)
    assert ordered[0].url.endswith("/a")


@pytest.mark.parametrize(
    "priority_text",
    ["not-a-number", "-1", "2", "nan", "inf", ""],
)
def test_bad_priority_is_ignored_not_guessed(tmp_path: Path, priority_text: str) -> None:
    body = (
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>https://site.test/x</loc><priority>{priority_text}</priority></url>"
        "</urlset>"
    ).encode()
    requests = _discover(_source(tmp_path), body)
    assert [item.url for item in requests] == ["https://site.test/x"]
    assert requests[0].priority == 0.0, f"非法 priority={priority_text!r} 应当被忽略"


def test_missing_hints_are_fine(tmp_path: Path) -> None:
    body = b"""<?xml version="1.0"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://site.test/a</loc></url>
</urlset>"""
    requests = _discover(_source(tmp_path), body)
    assert [item.url for item in requests] == ["https://site.test/a"]
    assert "sitemap_lastmod" not in requests[0].meta


def test_sitemapindex_still_works(tmp_path: Path) -> None:
    """★ 反向对照：新增的 `<url>` 分支不能影响嵌套地图（`sitemapindex`）。"""
    body = b"""<?xml version="1.0"?>
<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <sitemap><loc>https://site.test/sitemap-1.xml</loc></sitemap>
</sitemapindex>"""
    requests = _discover(_source(tmp_path), body)
    assert [item.url for item in requests] == ["https://site.test/sitemap-1.xml"]
