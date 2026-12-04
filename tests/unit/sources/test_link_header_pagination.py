"""`type: link-header` —— 按响应头 `Link: rel="next"` 翻页。

## 为什么要单独钉这一组

这是**只给响应头**的接口（GitHub / GitLab / EuropePMC / Elasticsearch 等）唯一的翻页方式。
在它存在之前，本项目只能"猜页码上限"或"从 JSON 体里找游标"—— 这两条都拿不到 Link 头，
于是这类接口**只能抓第一页**，而运行会**成功**：用户看到的是"采集完成"，
少掉的数据没有任何读数能反映出来。

所以这里的判据与游标通道逐条对齐（不是另立一套）：
只认配置声明的 rel、必须是 http(s)、重复地址必须**报错**而不是静默停、
历史长度有上限、诊断键名与游标通道一致。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.core.pagination import LINK_HEADER_SHAPE, detect_shape, validate_pagination
from omnicrawler.sources.sources import GenericSource


def _source(tmp_path: Path, pagination: dict) -> GenericSource:
    value = {
        "project": {"name": "link-header", "workspace": str(tmp_path / "ws")},
        "source": {"kind": "rest", "seeds": ["https://api.example.org/items"], "pagination": pagination},
        "http": {"resolve_dns": False, "respect_robots": False},
    }
    path = tmp_path / "link.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    return GenericSource(load_config(path))


def _result(link: str, *, url: str = "https://api.example.org/items", meta: dict | None = None) -> FetchResult:
    headers = {"content-type": "application/json"}
    if link:
        headers["link"] = link
    return FetchResult(
        CrawlRequest(url, meta=meta if meta is not None else {"root_url": url}),
        url, 200, headers, json.dumps({"items": []}).encode(), 0.05,
    )


# ── 契约侧 ───────────────────────────────────────────────────────────────


def test_link_header_shape_is_declared_and_detected() -> None:
    assert detect_shape({"type": "link-header"}) is LINK_HEADER_SHAPE
    assert detect_shape({"type": "link"}) is LINK_HEADER_SHAPE
    assert detect_shape({"type": "link_header"}) is LINK_HEADER_SHAPE
    # 只有 next_path 时仍是游标形状（不能被这次新增抢走）
    assert detect_shape({"next_path": "$.next"}).key == "cursor"


def test_link_header_rejects_cursor_field() -> None:
    """两种来源互斥：同时给 next_path 会变成「看起来生效、实际被忽略」的死键。"""
    assert validate_pagination({"type": "link-header"}) == []
    assert validate_pagination({"type": "link-header", "rel": "next"}) == []
    issues = validate_pagination({"type": "link-header", "next_path": "$.next"})
    assert issues and "next_path" in issues[0], issues


# ── 引擎侧 ───────────────────────────────────────────────────────────────


def test_follows_link_header_rel_next(tmp_path: Path) -> None:
    source = _source(tmp_path, {"type": "link-header"})
    follow = source._discover_api_next(
        _result('<https://api.example.org/items?page=2>; rel="next", '
                '<https://api.example.org/items?page=9>; rel="last"')
    )
    assert [item.url for item in follow] == ["https://api.example.org/items?page=2"]


def test_honours_custom_rel(tmp_path: Path) -> None:
    source = _source(tmp_path, {"type": "link-header", "rel": "last"})
    follow = source._discover_api_next(
        _result('<https://api.example.org/items?page=2>; rel="next", '
                '<https://api.example.org/items?page=9>; rel="last"')
    )
    assert [item.url for item in follow] == ["https://api.example.org/items?page=9"]


def test_relative_link_is_resolved_against_final_url(tmp_path: Path) -> None:
    source = _source(tmp_path, {"type": "link-header"})
    follow = source._discover_api_next(_result('</items?page=2>; rel="next"'))
    assert [item.url for item in follow] == ["https://api.example.org/items?page=2"]


@pytest.mark.parametrize(
    "link",
    [
        "",                                                   # 没有 Link 头
        '<https://api.example.org/items?page=9>; rel="last"',  # 有头但没有 next
    ],
)
def test_missing_next_is_a_clean_stop(tmp_path: Path, link: str) -> None:
    source = _source(tmp_path, {"type": "link-header"})
    result = _result(link)
    assert source._discover_api_next(result) == []
    assert result.meta["pagination_diagnostic"]["stop_reason"] in {
        "no_link_header", "no_matching_rel"
    }


def test_repeat_next_raises_instead_of_stopping_silently(tmp_path: Path) -> None:
    """★ 服务端把下一页指回已访问过的地址 ⇒ 必须**报错**。

    静默返回 [] 会让「循环了、少抓了」看起来像「本来就到此为止」——
    这正是本仓反复禁止的那类静默失败。
    """
    source = _source(tmp_path, {"type": "link-header"})
    first = source._discover_api_next(_result('<https://api.example.org/items?page=2>; rel="next"'))
    assert len(first) == 1
    looped = FetchResult(
        CrawlRequest(first[0].url, meta=first[0].meta),
        first[0].url, 200,
        {"content-type": "application/json", "link": '<https://api.example.org/items?page=2>; rel="next"'},
        b"{}", 0.05,
    )
    with pytest.raises(ValueError, match="已访问过"):
        source._discover_api_next(looped)
    assert looped.meta["pagination_diagnostic"]["stop_reason"] == "repeated_continuation"


def test_non_http_link_target_is_rejected(tmp_path: Path) -> None:
    source = _source(tmp_path, {"type": "link-header"})
    with pytest.raises(ValueError, match="Link 头"):
        source._discover_api_next(_result('<javascript:alert(1)>; rel="next"'))


def test_malformed_link_header_does_not_crash(tmp_path: Path) -> None:
    """Link 头来自不可信响应：未闭合尖括号/多余分号只该被跳过，不该让整轮失败。"""
    source = _source(tmp_path, {"type": "link-header"})
    result = _result('<https://api.example.org/items?page=2; rel="next"')
    assert source._discover_api_next(result) == []


def test_discovery_body_is_required_for_link_header(tmp_path: Path) -> None:
    """★ 装配守卫：Link 头在不归档响应的路径上也要能读到。

    漏掉这一支的表现与「翻页配置没写」完全一样（抓一页就成功），
    所以它必须由用例钉住，而不是靠读代码。
    """
    source = _source(tmp_path, {"type": "link-header"})
    assert source.requires_discovery_body(CrawlRequest("https://api.example.org/items")) is True
    # 附件不翻页
    assert source.requires_discovery_body(
        CrawlRequest("https://api.example.org/a.pdf", kind="asset")
    ) is False
    # 没配分页就照旧
    bare = _source(tmp_path, {})
    assert bare.requires_discovery_body(
        CrawlRequest("https://api.example.org/items")
    ) is False


@pytest.mark.parametrize("kind", ["crawl", "static_html", "focused", "incremental", "browser"])
def test_link_header_works_for_html_source_kinds(tmp_path: Path, kind: str) -> None:
    """★★ `link-header` 是 **HTTP 层**机制，不该只对 `rest`/`graphql` 生效。

    普通 HTML 列表页也常用 `Link: rel="next"` 翻页（WordPress / Ghost / 多数 CMS 的
    /page/N 列表）。此前这一支只在 rest/graphql 下调用，于是给 `kind: crawl` 配
    `type: link-header` **完全不生效、也不报错** —— 与「翻页配置没写」表现一模一样。

    ★ 反向：游标（`next_path`）**不应**对 HTML 生效（它要求 JSON 响应体），
    这一条由 `test_cursor_stays_rest_only` 钉住。
    """
    value = {
        "project": {"name": f"lh-{kind}", "workspace": str(tmp_path / f"ws-{kind}")},
        "source": {"kind": kind, "seeds": ["https://site.test/list"],
                   "pagination": {"type": "link-header"}},
        "http": {"resolve_dns": False, "respect_robots": False},
    }
    path = tmp_path / f"{kind}.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    source = GenericSource(load_config(path))

    body = b'<html><body><a href="/a">a</a></body></html>'
    result = FetchResult(
        CrawlRequest("https://site.test/list", meta={"root_url": "https://site.test/list"}),
        "https://site.test/list", 200,
        {"content-type": "text/html", "link": '<https://site.test/list?page=2>; rel="next"'},
        body, 0.05,
    )
    children = source.discover(result)
    urls = [item.url for item in children]
    assert "https://site.test/list?page=2" in urls, f"{kind} 没有跟随 Link 头：{urls}"
    assert result.meta["pagination_diagnostic"]["pagination_kind"] == "link-header"


def test_cursor_stays_rest_only(tmp_path: Path) -> None:
    """★ 反向对照：游标要求 JSON 响应体，对 HTML 来源不应生效（否则产生解析噪音）。"""
    value = {
        "project": {"name": "cursor-html", "workspace": str(tmp_path / "ws2")},
        "source": {"kind": "crawl", "seeds": ["https://site.test/list"],
                   "pagination": {"next_path": "$.next", "parameter": "cursor"}},
        "http": {"resolve_dns": False, "respect_robots": False},
    }
    path = tmp_path / "cursor-html.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    source = GenericSource(load_config(path))
    result = FetchResult(
        CrawlRequest("https://site.test/list", meta={"root_url": "https://site.test/list"}),
        "https://site.test/list", 200, {"content-type": "text/html"},
        b"<html><body><a href='/a'>a</a></body></html>", 0.05,
    )
    source.discover(result)
    assert "pagination_diagnostic" not in result.meta, "HTML 来源不该跑 JSON 游标解析"
