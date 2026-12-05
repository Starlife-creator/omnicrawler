"""robots.txt 里声明的 `Sitemap:` 必须**可见**（诊断面），但**不自动入队**。

## 为什么保守（先读后定）

把 sitemap 地址直接入队会**改变抓取范围** —— 既有模板（authenticated /
cookie-session / focused / incremental …）都靠 seeds + 链接发现工作，
一旦 robots 声明的 sitemap 被自动跟进，同一份配置在有/无 robots 声明的站点上
行为不同，新增地址还可能超出 `same_host` 与用户预期。

而「一条 URL 都发现不了」这个缺陷的**可解释性**缺口，用 `meta` 就够补：
用户与诊断面板能看到「站点声明了这些 sitemap，我们没有跟进」，
然后**显式**把它们写进 seeds（这是用户能控制的动作）。

## 判据

1. `attach_robots` 注入后，`discover` 把声明写进 `result.meta["robots_sitemaps"]`；
2. **不新增任何 CrawlRequest**（发现结果与未注入时逐条相同）；
3. 没注入策略 / 站点没声明 ⇒ 不写这个键（不写空列表制造噪音）；
4. 读取只走缓存，**不发请求**（注入的策略哪怕是活的也不触发加载）。
"""

from __future__ import annotations

from pathlib import Path

import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.sources.sources import GenericSource


def _source(tmp_path: Path, kind: str = "crawl") -> GenericSource:
    value = {
        "project": {"name": "robots-sitemaps", "workspace": str(tmp_path / "ws")},
        "source": {"kind": kind, "seeds": ["https://site.test/"]},
        "http": {"resolve_dns": False, "respect_robots": True},
    }
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    return GenericSource(load_config(path))


def _result(url: str = "https://site.test/") -> FetchResult:
    return FetchResult(
        CrawlRequest(url, meta={"root_url": url}),
        url,
        200,
        {"content-type": "text/html"},
        b'<html><body><a href="/a">a</a><a href="/b">b</a></body></html>',
        0.05,
    )


class _StubRobots:
    """只读缓存的假策略：记录 `sitemaps_for` 的调用，证明 discover 不发请求。"""

    def __init__(self, declared: tuple[str, ...]) -> None:
        self._declared = declared
        self.calls: list[str] = []

    def sitemaps_for(self, url: str) -> tuple[str, ...]:
        self.calls.append(url)
        return self._declared


def test_declared_sitemaps_are_recorded_in_meta(tmp_path: Path) -> None:
    source = _source(tmp_path)
    source.attach_robots(_StubRobots(("https://site.test/sitemap.xml",)))
    result = _result()
    source.discover(result)
    assert result.meta["robots_sitemaps"] == ["https://site.test/sitemap.xml"]


def test_sitemaps_never_become_discovered_requests(tmp_path: Path) -> None:
    """★★ 核心判据：声明**不得**改变发现结果（改变抓取范围会影响既有模板）。"""
    plain = _source(tmp_path)
    baseline = [item.url for item in plain.discover(_result())]

    source = _source(tmp_path)
    source.attach_robots(_StubRobots(("https://site.test/sitemap.xml", "https://site.test/news.xml")))
    discovered = [item.url for item in source.discover(_result())]

    assert discovered == baseline
    assert "https://site.test/sitemap.xml" not in discovered


def test_no_declaration_writes_no_key(tmp_path: Path) -> None:
    """★ 站点没声明 ⇒ 不写这个键（不写空列表制造噪音）。"""
    source = _source(tmp_path)
    source.attach_robots(_StubRobots(()))
    result = _result()
    source.discover(result)
    assert "robots_sitemaps" not in result.meta


def test_without_injection_nothing_changes(tmp_path: Path) -> None:
    """★ 没注入策略（单元 / 离线路径）⇒ 行为与既有模板完全一致。"""
    source = _source(tmp_path)
    result = _result()
    discovered = source.discover(result)
    assert "robots_sitemaps" not in result.meta
    assert [item.url for item in discovered]


def test_declaration_is_read_from_the_final_url(tmp_path: Path) -> None:
    """★ 重定向后按 `final_url` 读声明（那才是真正被抓的站点）。"""
    robots = _StubRobots(("https://www.site.test/sitemap.xml",))
    source = _source(tmp_path)
    source.attach_robots(robots)
    result = FetchResult(
        CrawlRequest("https://site.test/", meta={"root_url": "https://site.test/"}),
        "https://www.site.test/",
        200,
        {"content-type": "text/html"},
        b"<html></html>",
        0.05,
    )
    source.discover(result)
    assert robots.calls == ["https://www.site.test/"]


def test_reading_declarations_never_triggers_a_request(tmp_path: Path) -> None:
    """★ 只调 `sitemaps_for`（只读缓存），不调 `allowed` 之类会加载 robots 的入口。"""

    class _Strict:
        def __init__(self) -> None:
            self.reads: list[str] = []

        def sitemaps_for(self, url: str) -> tuple[str, ...]:
            self.reads.append(url)
            return ("https://site.test/s.xml",)

        def allowed(self, *_args: object, **_kwargs: object) -> bool:  # pragma: no cover
            raise AssertionError("discover 不得触发 robots 加载")

    robots = _Strict()
    source = _source(tmp_path)
    source.attach_robots(robots)
    source.discover(_result())
    assert robots.reads


def test_broken_policy_never_breaks_discovery(tmp_path: Path) -> None:
    """★ 声明读取失败不得让整轮发现中断（一条坏声明不该毁掉一次采集）。"""

    class _Broken:
        def sitemaps_for(self, _url: str) -> tuple[str, ...]:
            raise RuntimeError("boom")

    source = _source(tmp_path)
    source.attach_robots(_Broken())
    result = _result()
    discovered = source.discover(result)
    assert "robots_sitemaps" not in result.meta
    assert [item.url for item in discovered]


def test_page_level_declarations_are_recorded(tmp_path: Path) -> None:
    """★★ 响应头 `Content-Signal` / `X-Robots-Tag` 与文档内 `<meta name="robots">`
    必须留痕 —— 此前这三类字面量全仓零命中。"""
    source = _source(tmp_path)
    result = FetchResult(
        CrawlRequest("https://site.test/", meta={"root_url": "https://site.test/"}),
        "https://site.test/",
        200,
        {
            "content-type": "text/html",
            "Content-Signal": "ai-train=no",
            "X-Robots-Tag": "noindex",
        },
        b'<html><head><meta name="robots" content="noai"></head><body><a href="/a">a</a></body></html>',
        0.05,
    )
    source.discover(result)
    signals = result.meta["robots_page_signals"]
    assert signals["content_signal"] == {"ai-train": "no"}
    assert set(signals["directives"]) == {"noindex", "noai"}
    assert signals["ai_training_declined"] is True
    assert signals["indexing_declined"] is True


def test_page_level_declarations_never_change_discovery(tmp_path: Path) -> None:
    """★★ 只记录不拒绝：声明不得让任何链接被过滤掉。"""
    source = _source(tmp_path)
    result = FetchResult(
        CrawlRequest("https://site.test/", meta={"root_url": "https://site.test/"}),
        "https://site.test/",
        200,
        {"content-type": "text/html", "Content-Signal": "ai-train=no"},
        b'<html><head><meta name="robots" content="noindex, noai"></head>'
        b'<body><a href="/a">a</a><a href="/b">b</a></body></html>',
        0.05,
    )
    discovered = [item.url for item in source.discover(result)]
    assert discovered == ["https://site.test/a", "https://site.test/b"]


def test_no_page_declaration_writes_no_key(tmp_path: Path) -> None:
    """★ 没声明 ⇒ 不写这个键（不写空对象制造噪音）。"""
    source = _source(tmp_path)
    result = _result()
    source.discover(result)
    assert "robots_page_signals" not in result.meta


def test_page_declaration_is_recorded_for_every_crawling_kind(tmp_path: Path) -> None:
    """★ 声明记录与来源类型无关（sitemap/feed 走 XML 分支，另行覆盖）。"""
    for kind in ("crawl", "focused", "incremental", "media", "browser"):
        source = _source(tmp_path, kind=kind)
        source.attach_robots(_StubRobots(("https://site.test/s.xml",)))
        result = _result()
        source.discover(result)
        assert result.meta["robots_sitemaps"] == ["https://site.test/s.xml"], kind


def test_sitemap_kind_records_nothing_extra(tmp_path: Path) -> None:
    """★ `kind: sitemap` 走 XML 分支：那里用户已经显式给了地图地址。"""
    source = _source(tmp_path, kind="sitemap")
    source.attach_robots(_StubRobots(("https://site.test/s.xml",)))
    result = FetchResult(
        CrawlRequest("https://site.test/sitemap.xml"),
        "https://site.test/sitemap.xml",
        200,
        {"content-type": "application/xml"},
        b'<?xml version="1.0"?><urlset><url><loc>https://site.test/a</loc></url></urlset>',
        0.05,
    )
    discovered = source.discover(result)
    assert [item.url for item in discovered] == ["https://site.test/a"]
