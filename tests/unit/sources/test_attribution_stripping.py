"""纯归因查询参数在**入队前**剥离（同一篇文章只该抓一次）。

## 为什么

实测（2026-12-04）：一篇 `/article/1?utm_source=newsletter` 与
`/article/1?utm_source=twitter` 会被当作**两条不同请求各抓一次**。三个来源渠道
就是三倍请求量，而正文完全一样。

`quality.dupe_filter` 早就有剥离逻辑，但它只接在**取值归一**上 ——
去重对"已经拿到的值"生效，对"要不要发这个请求"不生效。本组用例钉住采集入口这一段。

## 判据（保守优先）

只剥**纯归因**参数（`utm_*` / `gclid` / `fbclid` / `msclkid` / `yclid` …）。
`ref` / `from` / `source` / `spm` **不剥** —— 它们在部分站点上确实参与内容选择，
剥错了会抓到另一个页面。宁可多抓一次，不可抓错。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.sources.sources import GenericSource, _strip_attribution


def _source(tmp_path: Path, crawl: dict | None = None) -> GenericSource:
    value = {
        "project": {"name": "dedupe", "workspace": str(tmp_path / "ws")},
        "source": {"kind": "crawl", "seeds": ["https://site.test/"]},
        "http": {"resolve_dns": False, "respect_robots": False},
    }
    if crawl is not None:
        value["crawl"] = crawl
    path = tmp_path / "task.yaml"
    path.write_text(yaml.safe_dump(value), encoding="utf-8")
    return GenericSource(load_config(path))


def _page(*hrefs: str) -> FetchResult:
    body = "<html><body>" + "".join(f'<a href="{href}">{href}</a>' for href in hrefs) + "</body></html>"
    return FetchResult(
        CrawlRequest("https://site.test/", meta={"root_url": "https://site.test/"}),
        "https://site.test/", 200, {"content-type": "text/html"}, body.encode("utf-8"), 0.05,
    )


# ── 纯函数 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://s.test/a?utm_source=x", "https://s.test/a"),
        ("https://s.test/a?utm_source=x&utm_medium=y", "https://s.test/a"),
        ("https://s.test/a?gclid=1&page=2", "https://s.test/a?page=2"),
        # ★ 参与内容选择的参数必须保留
        ("https://s.test/a?ref=home", "https://s.test/a?ref=home"),
        ("https://s.test/a?source=archive", "https://s.test/a?source=archive"),
        ("https://s.test/a?from=list", "https://s.test/a?from=list"),
        # 没有查询串：原样返回（同一个对象语义即可）
        ("https://s.test/a", "https://s.test/a"),
    ],
)
def test_strip_attribution(url: str, expected: str) -> None:
    assert _strip_attribution(url) == expected


def test_strip_keeps_parameter_order() -> None:
    """不排序：排序会让"同一页的两种写法"在别的环节再分叉一次。"""
    assert _strip_attribution("https://s.test/a?b=2&a=1&utm_source=x") == "https://s.test/a?b=2&a=1"


# ── 装配：discover 阶段真的剥了 ──────────────────────────────────────────


def test_three_utm_variants_collapse_to_one_request(tmp_path: Path) -> None:
    source = _source(tmp_path)
    discovered = source.discover(
        _page(
            "/article/1?utm_source=newsletter",
            "/article/1?utm_source=twitter",
            "/article/1",
        )
    )
    assert [item.url for item in discovered] == ["https://site.test/article/1"], (
        f"三个 utm 变体应当折叠成一条请求，实际: {[item.url for item in discovered]}"
    )
    assert len({item.fingerprint for item in discovered}) == 1


def test_switch_off_restores_previous_behaviour(tmp_path: Path) -> None:
    """★ 配置可关：`crawl.dedupe_tracking_params: false` 时行为与修前逐字一致。"""
    source = _source(tmp_path, {"dedupe_tracking_params": False})
    discovered = source.discover(
        _page("/article/1?utm_source=newsletter", "/article/1?utm_source=twitter")
    )
    assert len(discovered) == 2


def test_content_selecting_params_are_never_stripped(tmp_path: Path) -> None:
    """★ 反向对照：`?source=` 参与内容选择的站点上，剥掉就会抓错页。"""
    source = _source(tmp_path)
    discovered = source.discover(
        _page("/a?source=archive", "/a?source=live")
    )
    assert {item.url for item in discovered} == {
        "https://site.test/a?source=archive",
        "https://site.test/a?source=live",
    }


# ── ★ 2026-12-04：按站点补充"纯追踪"参数（默认空）─────────────────────


def test_strip_extra_params_defaults_to_empty(tmp_path: Path) -> None:
    """★ 默认空 ⇒ 行为与内置名单一致：`ref` / `source` 仍**不**剥。

    这不是"漏了配置"，是刻意的保守：它们在部分站点上参与内容选择，
    剥错会抓到**另一个页面**且不报错。
    """
    source = _source(tmp_path)
    discovered = source.discover(_page("/a?ref=x", "/a?ref=y"))
    assert {item.url for item in discovered} == {
        "https://site.test/a?ref=x",
        "https://site.test/a?ref=y",
    }


def test_strip_extra_params_adds_site_specific_knowledge(tmp_path: Path) -> None:
    """维护者显式加 `ref` 之后，它就被剥掉并折叠成一条请求。"""
    source = _source(tmp_path, {"strip_extra_params": ["ref"]})
    discovered = source.discover(_page("/a?ref=x", "/a?ref=y"))
    assert [item.url for item in discovered] == ["https://site.test/a"]


def test_strip_extra_params_is_case_insensitive(tmp_path: Path) -> None:
    source = _source(tmp_path, {"strip_extra_params": ["REF", "Utm_Source"]})
    discovered = source.discover(_page("/a?ref=x", "/a"))
    assert [item.url for item in discovered] == ["https://site.test/a"]


def test_strip_extra_params_never_removes_builtin_safety(tmp_path: Path) -> None:
    """★ 反向对照：加自定名单**不会**让内置归因参数重新变成"要抓"。

    合并是"只增不减"：内置的那些在已核实站点上安全，不能被覆盖掉。
    """
    source = _source(tmp_path, {"strip_extra_params": ["whatever"]})
    discovered = source.discover(_page("/a?utm_source=x", "/a"))
    assert [item.url for item in discovered] == ["https://site.test/a"]
