"""链接发现与来源类型注册表。

A-P3-18 信任边界说明：``source.follow_xpath`` 等表达式来自**本地任务配置**，
按既定设计由操作者本人编写，配置文件写入即视为受信，执行时不再二次沙化。
若未来引入远程 / 市场来源任务配置，表达式必须先经 ``core/ast_evaluator`` 节点
白名单校验（钩子落点在归属外模块，见分片 A 回传报告 A-P3-18 待办），不得直接
把远程表达式送入本模块的 ``xpath`` / 提取器执行路径。
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import logging
import math
import random
import re
import urllib.parse
import zlib
from collections.abc import Mapping
from typing import Any
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree as SafeET

from ..core.config import AppConfig
from ..core.detail_routing import matches_detail, terminal_detail_paths
from ..core.models import CrawlRequest, FetchResult
from ..core.pagination import body_location_payload_error
from ..core.priority_learning import PriorityLearning
from ..core.utils import canonicalize_url
from ..extraction.extractors import decode_body, json_path
from ..extraction.html_tools import (
    canonical_link,
    discover_links,
    document_base_url,
    node_attr,
    parse_html_shared,
    select_nodes,
)
from ..fetching.http_client import encode_request_payload
from ..security.robots_signals import signals_from_headers, signals_from_html

# B02-027：source.kind 单一真源。定义在 `sources/kinds.py`（**叶子模块**，无重依赖），
# 这里 re-export 供既有调用方使用。
#
# ★ 2026-11-28：定义从本文件移到叶子模块，因为 `gui/core/validator.py` 只需要
#   那 22 个字符串，却因此把本模块的 `defusedxml` / bs4 / http_client 全拖进
#   GUI 启动路径（实测 245.8 ms -> 101.9 ms）。
from .kinds import (  # noqa: F401 - re-export
    GENERIC_SOURCE_KINDS,
    SITE_ADAPTER_KINDS,
    SUPPORTED_SOURCE_KINDS,
)

LOGGER = logging.getLogger(__name__)

# B02-027：source.kind 单一真源（定义在 `sources/kinds.py`，本模块 re-export）。


class GenericSource:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.source = config.section("source")
        self.kind = config.source_kind
        self.priority_learning: PriorityLearning | None = (
            PriorityLearning() if config.section("crawl").get("priority_learning") is True else None
        )
        self._detail_path_prefixes = tuple(
            dict.fromkeys(prefix.rstrip("/") for prefix in config.section("crawl").get("priority_detail_paths", []))
        )
        #: 本次运行中「页面声明的 canonical 与自身 URL 不一致」的页数。
        #: **只用于观测**：它不改变任何抓取行为（见 discover() 里的说明）。
        self._canonical_mismatch_seen = 0
        #: 由管线注入的 robots 策略（**只读使用**）。见 :meth:`attach_robots`。
        self._robots: Any | None = None

    def attach_robots(self, policy: Any) -> None:
        """注入 robots 策略，供 :meth:`discover` **只读**取已缓存的声明。

        ★ 2026-12-05：为什么是「注入」而不是本类自己构造 —— 站点声明只有
        `RobotsPolicy` 加载过 robots.txt 之后才有，而加载发生在抓取阶段
        （`pipeline/_fetch.py` 调 `robots.allowed`）。本类自己构造一个实例
        只会得到**永远为空**的缓存，还会多出一次不该有的出网请求。

        ★ 注入后也**只读缓存**（`sitemaps_for` 与 `crawl_delay_for` 同一纪律）：
        不发请求、不改抓取范围。是否把 sitemap 当发现入口，见 :meth:`discover`。
        """
        self._robots = policy

    def robots_sitemaps(self, url: str) -> tuple[str, ...]:
        """该地址所属站点在 robots.txt 里声明的 `Sitemap:` 地址（只读缓存）。

        没注入策略 / 没声明 / robots 尚未加载 ⇒ 空元组（**不额外发请求**）。
        """
        reader = getattr(self._robots, "sitemaps_for", None)
        if not callable(reader):
            return ()
        try:
            declared = reader(url)
        except Exception:  # noqa: BLE001 - 声明读取失败不得让整轮发现中断
            LOGGER.debug("读取 robots 的 Sitemap 声明失败: %s", url, exc_info=True)
            return ()
        return tuple(str(item) for item in (declared or ()) if str(item).strip())

    def requires_discovery_body(self, request: CrawlRequest) -> bool:
        """翻页依据必须每轮都读到，**包括没有原始归档时**。

        ★ 2026-12-04：补上 `link-header`。它的依据是**响应头**，而 `FetchResult.headers`
        在不归档响应的路径上同样可用 —— 漏掉这一支会让「只有响应头给下一页」的接口
        每轮都拿不到 Link 头，表现与「翻页配置没写」完全一样（抓一页就"成功"）。
        """
        if request.kind == "asset":
            return False
        pagination = self.source.get("pagination", {})
        if _is_link_header_pagination(pagination):
            return True
        return bool(pagination.get("next_path"))

    def seed(self) -> list[CrawlRequest]:
        if self.kind == "file" and self.source.get("local_files") is not None:
            from .local_files import seed
            return seed(self.config)
        requests: list[CrawlRequest] = []
        for raw in self.source.get("seeds", []):
            request = self._seed_request(raw)
            if request is not None:
                requests.append(request)
        pagination = self.source.get("pagination", {})
        if pagination.get("type") == "page" and requests:
            start = int(pagination.get("start", 1))
            end = int(pagination.get("end", start))
            step = max(1, int(pagination.get("step", 1)))
            name = str(pagination.get("parameter", "page"))
            # S2.5.7：每个 seed 请求都进入分页逻辑，不再只保留 requests[0]
            paged: list[CrawlRequest] = []
            for template in requests:
                for page in range(start, end + 1, step):
                    url = _with_query(template.url, {name: page})
                    body = template.body
                    if template.method == "POST" and pagination.get("location") == "body":
                        # ★ 2026-09-30 修：此前是 `dict(self.source.get("payload", {}))` ⇒
                        #   ① payload 是字符串/数字等**非映射真值**时抛裸 `ValueError`
                        #      （`dict("abc")`，没有任何上下文）；
                        #   ② `payload:`（显式 null）时 `get` 返回 None ⇒ 裸 `TypeError`。
                        #   现在：空值一律当"没有请求体"（`or {}`），非映射真值给**指名道姓**的
                        #   报错；判据与文案的唯一真源＝`core.pagination.body_location_payload_error`
                        #   （同一判据也在 `validate_config` 里做启动前校验 ⇒ 正常情况下到不了这里）。
                        payload = self.source.get("payload") or {}
                        payload_issue = body_location_payload_error(payload)
                        if payload_issue:
                            raise ValueError(payload_issue)
                        payload = dict(payload)
                        payload[name] = page
                        body, _ = encode_request_payload(template.method, payload, "application/json")
                    paged.append(CrawlRequest(
                        url, template.method, dict(template.headers), body, template.kind,
                        template.render, template.priority, 0, None,
                        {**template.meta, "page": page},
                    ))
            requests = paged
        return requests

    def _seed_request(self, raw: Any) -> CrawlRequest | None:
        if isinstance(raw, dict):
            url = str(raw["url"])
            method = str(raw.get("method", "GET")).upper()
            headers = {str(k): str(v) for k, v in raw.get("headers", {}).items()}
            body, payload_headers = encode_request_payload(method, raw.get("payload"), str(raw.get("content_type", "application/json")))
            headers = {**payload_headers, **headers}
            return CrawlRequest(url, method, headers, body, str(raw.get("kind", "page")), bool(raw.get("render", False)), meta={"root_url": url})
        url = str(raw)
        # N2：url_list 导入源做状态化清洗，区分「协议不受支持」与「无法识别」，
        # 不再静默丢弃（采集链路仅支持 http/https）
        if self.kind == "url_list":
            from .url_cleaner import clean_url_status

            cleaned, status = clean_url_status(url)
            if cleaned is None:
                if status.startswith("unsupported:"):
                    LOGGER.warning("url_list 跳过不受支持的协议 seed: %.80r（%s）", url, status)
                elif status == "no_scheme":
                    LOGGER.warning("url_list 跳过无法识别的 seed: %.80r", url)
                return None
            url = cleaned
        method = str(self.source.get("method", "GET")).upper()
        headers = {str(k): str(v) for k, v in self.source.get("headers", {}).items()}
        render = self.kind == "browser"
        body = None
        if self.kind in {"rest", "site_mediawiki", "site_oai_pmh"}:
            url = _with_query(url, self.source.get("params", {}))
        if self.kind == "rest":
            body, payload_headers = encode_request_payload(method, self.source.get("payload"), str(self.source.get("content_type", "application/json")))
            headers = {**payload_headers, **headers}
        elif self.kind == "graphql":
            query = str(self.source.get("query", ""))
            query_file = self.source.get("query_file")
            if query_file:
                path = self.config.resolve(query_file)
                query = path.read_text(encoding="utf-8")
            body, payload_headers = encode_request_payload("POST", {"query": query, "variables": self.source.get("variables", {})}, "application/json")
            method, headers = "POST", {**payload_headers, **headers}
        elif self.kind == "form":
            body, payload_headers = encode_request_payload(method, self.source.get("fields", {}), "application/x-www-form-urlencoded")
            headers = {**payload_headers, **headers}
        return CrawlRequest(
            url=url, method=method, headers=headers, body=body,
            kind="asset" if self.kind == "file" else "page", render=render,
            meta={"root_url": url, "source_kind": self.kind},
        )

    def discover(self, result: FetchResult) -> list[CrawlRequest]:
        if self.kind == "file" and self.source.get("local_files") is not None:
            return []
        if self.kind in {"sitemap", "feed"}:
            return self._discover_xml(result)
        discovered: list[CrawlRequest] = []
        result.meta["discovery_filtered_links"] = []
        # ★ 2026-12-05：robots.txt 里声明的 `Sitemap:` **只记进诊断，不作为发现入口**。
        #
        #   为什么保守（先读后定，见本仓「改变发现行为会影响既有模板」）：
        #   * 把 sitemap 地址直接入队会**改变抓取范围** —— 既有模板（authenticated /
        #     cookie-session / focused / incremental …）都靠 seeds + 链接发现工作，
        #     一旦 robots 声明的 sitemap 被自动跟进，同一份配置在有/无 robots 声明的
        #     站点上行为不同，且新增的地址可能超出 `same_host` 与用户预期；
        #   * 而「一条 URL 都发现不了」这个缺陷的可解释性缺口，用 `meta` 就够补：
        #     用户与诊断面板能看到「站点声明了这些 sitemap，我们没有跟进」，
        #     然后**显式**把它们写进 seeds（这是用户能控制的动作）。
        #
        #   判据：只读缓存（`robots_sitemaps` 不发请求）；**不新增任何 CrawlRequest**；
        #   写进 `result.meta["robots_sitemaps"]`，供诊断与交付物核对。
        declared_sitemaps = self.robots_sitemaps(result.final_url or result.request.url)
        if declared_sitemaps:
            result.meta["robots_sitemaps"] = list(declared_sitemaps)
        # ★ 2026-12-05：**本页**的 AI / 索引声明（响应头 `Content-Signal` /
        #   `X-Robots-Tag` 与文档内 `<meta name="robots">`）同样要留痕。
        #
        #   此前这三类字面量全仓零命中 ⇒ 站点用 `Content-Signal: ai-train=no`
        #   明确拒绝 AI 训练用途，我们既不读也不记，交付物里的合规叙述无法覆盖真实行为。
        #
        #   ★ 判据：**只记录，不拒绝**（与 `security/robots_signals.py` 同一口径）——
        #   自动拒绝会与用户显式授权冲突，且 Content-Signal 不是 IETF 标准、aipref 仍是草案。
        #   写进 `result.meta["robots_page_signals"]` 供诊断与后续审计接线读取；
        #   **不改变任何抓取/入队判定**。
        page_signals = signals_from_headers(result.headers)
        if "html" in result.content_type:
            page_signals = page_signals.merge(signals_from_html(decode_body(result)))
        if not page_signals.is_empty:
            result.meta["robots_page_signals"] = page_signals.to_dict()
        if "html" in result.content_type:
            # ★ 2026-11-27：共享解析（只读契约）—— 提取阶段刚刚解析过同一份字节。
            document = parse_html_shared(decode_body(result))
            base_url = document_base_url(document, result.final_url)
            # browser 也参与链接发现：浏览器源同样受 crawl.max_pages / max_depth /
            # same_host 约束（既有模板 authenticated/cookie-session、
            # generic/infinite-scroll 都声明了 max_depth），把它排除在外会让
            # "用浏览器抓分页列表"根本无法翻页——分析器只好退化成"点击下一页"
            # 动作，而该动作在入口页也执行，反而毁掉第一页。
            can_crawl = self.kind in {"crawl", "focused", "incremental", "media", "browser"}
            download = self.config.section("download")
            extensions = tuple(str(item).lower() for item in download.get("extensions", []))
            # A-P3-18：follow_xpath 仅接受本地受信任务配置；远程/市场来源表达式
            # 须先过 core/ast_evaluator 白名单校验（归属外钩子，待集成步骤落地）。
            follow_xpath = str(self.source.get("follow_xpath") or "").strip()
            allowed_links = None
            if follow_xpath:
                from lxml import html as lxml_html

                root = lxml_html.fromstring(decode_body(result))
                selected = root.xpath(follow_xpath)
                if not isinstance(selected, list):
                    raise ValueError("source.follow_xpath 必须选择链接元素或其 @href 属性")
                allowed_links = set()
                for node in selected:
                    if hasattr(node, "get") and node.get("href"):
                        allowed_links.add(str(node.get("href")).strip())
                    elif (getattr(node, "is_attribute", False) and getattr(node, "attrname", None) == "href"
                          and getattr(node.getparent(), "tag", "") == "a"):
                        # An XPath ending in /@href returns a smart string, not an
                        # element. Never promote arbitrary scalar/text results to links.
                        allowed_links.add(str(node).strip())
            # ★ 2026-12-04：记录本页声明的规范地址。它回答的是「这一页的正式入口是哪个」，
            #   用于诊断（"我抓到的 URL 与站点声明的规范地址不一致"）与后续去重。
            #   **不在这里改写 frontier**：改写会让"抓到的 URL"与"用户给的 URL"对不上，
            #   而断点恢复依赖前者。
            declared_canonical = canonical_link(document)
            if declared_canonical:
                result.meta["declared_canonical"] = declared_canonical
                # ★ 2026-12-04：**只测量、不改变抓取**。
                #   接 canonical 去重需要先知道命中率有多高 —— 现在是 0 数据。
                #   改写 frontier 会破坏指纹与断点恢复（`CrawlRequest.fingerprint`
                #   用 self.url，且 frontier 存的也是它），所以接线必须走
                #   `mark_redirect_target_done` 那种 alias 形态，且需先有证据。
                resolved_canonical = canonicalize_url(base_url, declared_canonical)
                if resolved_canonical and resolved_canonical != canonicalize_url(
                    result.final_url, result.final_url
                ):
                    self._canonical_mismatch_seen += 1
                    result.meta["canonical_mismatch"] = True
            # ★ 2026-12-04：纯归因参数（utm_* / gclid / fbclid …）在**入队前**剥掉。
            #   实测：同一篇文章的三个 `?utm_source=...` 变体会被当成三条不同请求各抓一次。
            #   `quality.dupe_filter` 早就有这个逻辑，但它只接在**取值归一**上，
            #   采集入口没接 —— 于是"去重"只对已经拿到的值生效，对网络请求不生效。
            crawl_section = self.config.section("crawl")
            strip_attribution = bool(crawl_section.get("dedupe_tracking_params", True))
            #: 维护者按站点补充的"纯追踪"参数（小写）。默认空 ⇒ 只剥内置名单。
            extra_strip = frozenset(
                str(item).strip().casefold()
                for item in (crawl_section.get("strip_extra_params") or [])
                if str(item).strip()
            )
            # ★ 剥离后必须**再按最终 URL 去重一次**：`discover_links` 的去重发生在
            #   **原始 href** 上（三个不同的 `?utm_source=` 是三个不同字符串），
            #   剥完它们才变成同一个地址。少了这一步，三个变体仍会各自入队 ——
            #   本用例第一版就是这么发现问题的（`Left contains 2 more items`）。
            # Annotate only existing discoverable anchors. Neither a <link> in <head>
            # nor a selector pointing outside follow_xpath grants a new target.
            rotation = crawl_section.get("priority_pagination", {})
            next_urls: set[str] = set()
            if rotation and crawl_section.get("strategy") == "priority" and can_crawl:
                selector = rotation.get("selector")
                for node in select_nodes(document, selector or "a[rel]"):
                    if (getattr(node, "name", None) or getattr(node, "tag", None)) != "a":
                        continue
                    if not selector and "next" not in (node_attr(node, "rel") or "").casefold().split():
                        continue
                    href = node_attr(node, "href")
                    target = canonicalize_url(base_url, href) if href else None
                    if target:
                        next_urls.add(_strip_attribution(target, extra_strip) if strip_attribution else target)
            http_first = self._http_first_details(result, document, base_url, strip_attribution, extra_strip)
            seen_targets: set[str] = set()
            for href, label, link_kind in discover_links(document):
                url = canonicalize_url(base_url, href)
                if not url:
                    continue
                if strip_attribution:
                    url = _strip_attribution(url, extra_strip)
                key = f"{link_kind}|{url}"
                if key in seen_targets:
                    continue
                seen_targets.add(key)
                path = urllib.parse.urlsplit(url).path.lower()
                is_attachment = bool(extensions and path.endswith(extensions))
                is_media = link_kind == "media"
                if is_attachment and download.get("enabled"):
                    discovered.append(self._child(result, url, "asset", label))
                elif is_media and (download.get("media") or self.kind == "media"):
                    discovered.append(self._child(result, url, "asset", label))
                elif can_crawl and link_kind == "link":
                    child = self._child(result, url, "page", label, html_page=True)
                    if allowed_links is None or href.strip() in allowed_links:
                        if url in next_urls:
                            child.meta["_priority_next"] = True
                        elif not is_attachment and url in http_first:
                            child.render = False
                        discovered.append(child)
                    else:
                        result.meta["discovery_filtered_links"].append({
                            "fingerprint": child.fingerprint, "url": child.url, "kind": child.kind,
                            "depth": child.depth, "decision": "follow_filter", "reason": "source.follow_xpath",
                        })
        # ★ 2026-12-04 修：`link-header` 是 **HTTP 层**的机制，与来源类型无关 ——
        #   普通 HTML 列表页也常用 `Link: rel="next"` 翻页（WordPress / Ghost / 多数 CMS 的
        #   REST 列表、以及不少站点的 /page/N）。此前这一支只在 rest/graphql 下调用，
        #   于是给 `kind: crawl` 配 `type: link-header` **完全不生效、也不报错** ——
        #   与「翻页配置没写」表现一模一样（只抓第一页，运行成功）。
        #   游标（`next_path`）仍只对 rest/graphql 生效：它要求 **JSON 响应体**，
        #   对 HTML 页面无意义（真去解析会得到 invalid_pagination_response 的噪音）。
        if self.kind in {"rest", "graphql"}:
            discovered.extend(self._discover_api_next(result))
        elif _is_link_header_pagination(self.source.get("pagination", {})):
            discovered.extend(self._discover_api_next(result))
        if self.config.section("crawl").get("priority_pagination"):
            for child in discovered:
                if child.meta.get("_api_pagination_generated"):
                    child.meta["_priority_next"] = True
        return discovered

    def _http_first_details(
        self, result: FetchResult, document: Any, base_url: str, strip: bool, extras: frozenset[str],
    ) -> set[str]:
        if self.config.trial or not self.source.get("http_first_detail_paths"):
            return set()
        paths = terminal_detail_paths(self.config.raw, result)
        if not paths:
            return set()
        # discover_links merges repeated hrefs and includes iframes. Only a plain
        # anchor qualifies; page turns and frames win across normalized aliases.
        candidates: set[str] = set()
        excluded: set[str] = set()
        for node in (select_nodes(document, "a[href]") + select_nodes(document, "link[rel]")
                     + select_nodes(document, "iframe[src]")):
            tag = getattr(node, "name", None) or getattr(node, "tag", None)
            href = node_attr(node, "src" if tag == "iframe" else "href")
            url = canonicalize_url(base_url, href) if href else None
            if not href or not url:
                continue
            if strip:
                url = _strip_attribution(url, extras)
            rel = (node_attr(node, "rel") or "").casefold().split()
            if {"next", "prev", "previous", "first", "last"}.intersection(rel):
                excluded.add(url)
            elif (tag == "a" and node_attr(node, "onclick") is None and node_attr(node, "download") is None
                  and matches_detail(paths, result.final_url, url, href)):
                candidates.add(url)
            else:
                excluded.add(url)
        return candidates - excluded

    def _child(self, result: FetchResult, url: str, kind: str, label: str, *, html_page: bool = False) -> CrawlRequest:
        keywords = [str(item).casefold() for item in self.config.section("crawl").get("focus_keywords", [])]
        score = sum(1 for word in keywords if word in f"{url} {label}".casefold())
        priority: float
        strategy = self.config.section("crawl").get("strategy", "bfs")
        if strategy == "dfs":
            priority = result.request.depth + 1
        elif strategy == "random":
            priority = random.random()
        else:
            priority = float(score)
            if html_page and strategy == "priority" and self._detail_path_prefixes:
                # Match only the canonical URL's literal, case-sensitive path.
                # Independent of anchor/host/query and segment-safe (/book != /booklet).
                # The bonus outranks any number of keyword matches; overlapping
                # prefixes count only once. Pagination turns and policy stay unchanged.
                path = urllib.parse.urlsplit(url).path
                if any(path == prefix or path.startswith(prefix + "/") for prefix in self._detail_path_prefixes):
                    priority += len(keywords) + 1
        meta: dict[str, Any] = {
            "root_url": result.request.meta.get("root_url", result.request.url), "anchor": label,
        }
        if strategy == "priority" and html_page and kind == "page" and self.priority_learning is not None:
            # Learn only from links not yet visited: URL shape and anchor text are
            # available before admission. The stored base keeps later rescoring
            # additive with explicit keyword/detail hints rather than replacing them.
            child_depth = result.request.depth + 1
            features = self.priority_learning.features(url, label, child_depth)
            meta["_learning_base"] = priority
            priority = round(priority + self.priority_learning.predict(features), 6)
            self.priority_learning.scored_links += 1
        return CrawlRequest(
            url=url, kind=kind, priority=priority, depth=result.request.depth + 1,
            # 继承父请求的 render：浏览器源发现的子页必须同样渲染。否则同一页在
            # "种子（渲染）"与"子链接（HTTP）"两条路径下产出不同字节 → 内容哈希
            # 不同 → 去重失效、同一页被重复采集（实测 scrapethissite：apex 种子
            # 重定向到 www 后，页面自链接又被当新页抓一次 → 250 条变 500 条），
            # 且 JS 渲染的分页页（quotes.toscrape.com/js/page/N）拿不到内容。
            render=result.request.render,
            parent_url=result.final_url,
            meta=meta,
        )

    def _discover_xml(self, result: FetchResult) -> list[CrawlRequest]:
        try:
            # B08-003：sitemap/feed 解析用 defusedxml（禁 DTD/外部实体，防 XXE/billion-laughs）
            root = SafeET.fromstring(_xml_payload(result))
        except (ParseError, ValueError):
            return []
        urls: list[str] = []
        #: sitemap 里每个 `<url>` 的 (lastmod, priority)，按 loc 索引 —— 用于排序。
        sitemap_hints: dict[str, tuple[str, float]] = {}
        if self.kind == "sitemap":
            # ★ 2026-12-04：**读 `<lastmod>` 与 `<priority>`**。
            #
            #   此前只取 `<loc>`，两个字段全部丢弃。后果在大站上很直接：
            #   sitemap 常有 5 万条、而 `crawl.max_pages` 只给 100 时，
            #   实际抓哪些页**完全由文档顺序决定** —— 也就是"随机"。
            #   而 sitemap 的 `priority` 与 `lastmod` 正是站点告诉我
            #   「哪些页更重要 / 更新更近」的**唯一标准说法**。
            #
            #   判据：
            #   * `priority` 归一到 0..1，只影响**入队优先级**（不影响是否抓）；
            #   * `lastmod` 写进 `meta["sitemap_lastmod"]`，供增量与诊断使用；
            #   * 两者都**容错**：缺失 / 非数字 / 越界 ⇒ 忽略该字段，不猜。
            # ★ **必须同时认 `<url>` 与 `<sitemap>`**：后者是 sitemapindex（嵌套地图）的条目，
            #   它同样以 `<loc>` 给出子地图地址。第一版只认 `<url>`，于是 **sitemapindex
            #   一条都发现不了** —— 已被 `test_sitemapindex_still_works` 当场抓到
            #   （那条用例是故意留的反向对照，正是为了防这次这种"改一处坏另一处"）。
            for url_node in root.iter():
                if url_node.tag.rsplit("}", 1)[-1].lower() not in {"url", "sitemap"}:
                    continue
                loc = ""
                lastmod = ""
                priority: float | None = None
                for child in url_node:
                    name = child.tag.rsplit("}", 1)[-1].lower()
                    text = (child.text or "").strip()
                    if name == "loc" and text:
                        loc = text
                    elif name == "lastmod" and text:
                        lastmod = text
                    elif name == "priority" and text:
                        try:
                            declared_priority = float(text)
                        except ValueError:
                            priority = None
                        else:
                            priority = (
                                declared_priority
                                if math.isfinite(declared_priority)
                                and 0.0 <= declared_priority <= 1.0
                                else None
                            )
                if loc:
                    urls.append(loc)
                    sitemap_hints[loc] = (lastmod, priority if priority is not None else 0.0)
        else:
            # ★ 2026-12-04：feed（RSS/Atom）的**发布时间**同样要读。
            #   它与 sitemap 的 `<lastmod>` 是同一件事：站点在告诉我们"哪条更新"。
            #   此前只取 `<link>`，于是 `crawl.max_pages` 截断时，抓到的是
            #   **文档顺序的前 N 条** —— 对按期倒序的 feed 通常没问题，
            #   但不少 feed 是按创建时间或人工编排，用户拿到的是"最老的一批"。
            feed_dates: dict[str, str] = {}
            for entry in root.iter():
                tag = entry.tag.rsplit("}", 1)[-1].lower()
                if tag not in {"item", "entry"}:
                    continue
                link = ""
                published = ""
                for child in entry:
                    child_tag = child.tag.rsplit("}", 1)[-1].lower()
                    text = (child.text or "").strip()
                    if child_tag == "link":
                        # RSS: <link>文本</link>；Atom: <link href="..."/>（可能多个 rel）
                        rel = str(child.attrib.get("rel", "")).strip().lower()
                        href = str(child.attrib.get("href", "")).strip()
                        if href and rel in {"", "alternate"} and not link:
                            link = href
                        elif text and not link:
                            link = text
                    elif child_tag in {"pubdate", "published", "updated"} and text and not published:
                        published = text
                if link:
                    urls.append(link)
                    if published:
                        feed_dates[link] = published
        requests: list[CrawlRequest] = []
        for value in dict.fromkeys(urls):
            url = canonicalize_url(result.final_url, value)
            if not url:
                continue
            lastmod, priority = sitemap_hints.get(value, ("", 0.0))
            meta: dict[str, Any] = {
                "root_url": result.request.meta.get("root_url", result.request.url),
            }
            if lastmod:
                meta["sitemap_lastmod"] = lastmod
            elif self.kind == "feed":
                feed_date = feed_dates.get(value, "")
                if feed_date:
                    # 与 sitemap 的 lastmod **同名字段**：两者语义相同（这条内容何时更新过），
                    # 用两个键会让增量与诊断各写一份判断。
                    meta["sitemap_lastmod"] = feed_date
            requests.append(CrawlRequest(
                url, depth=result.request.depth + 1, parent_url=result.final_url,
                # ★ `priority` 直接进 CrawlRequest：frontier 与调度按它排序
                #   （`crawl.strategy=priority` 时是主排序键；bfs 下作为同深度内的次序）。
                #   范围仍在 [0, 1]，与站点声明同量纲。
                priority=priority,
                meta=meta,
            ))
        return requests

    def _discover_link_header_next(self, request_result: FetchResult, pagination: Mapping[str, Any]) -> list[CrawlRequest]:
        """`type: link-header`：按响应头 `Link: <...>; rel="next"` 生成下一页请求。

        ## 为什么这条通道值得单独存在

        GitHub / GitLab / EuropePMC / Elasticsearch 等大量 REST API 的分页链接**只在响应头**里。
        此前本项目只有两条路：猜页码上限（`type: page`, `end: 10` —— 猜少了丢数据、
        猜多了打空页），或从 JSON 体里找游标字段（`next_path`）。两者都拿不到 Link 头，
        于是这类接口**只能抓第一页**，而运行会成功 —— 用户看到的是"采集完成"。

        ## 判据（与游标通道逐条对齐，不另立一套）

        1. **只认配置里声明的 rel**（缺省 `next`），不从页面/正文里找；
        2. **必须是绝对 http(s) 地址**：相对地址按 `result.final_url` 补全，补不出即停；
        3. **重复地址判停并报错**（`repeated_continuation`）：服务端给回已访问过的下一页，
           说明循环了 —— 静默停会让"少了几页"看起来像"本来就只有这些"；
        4. **历史长度上限**与游标通道一致（2000），防无界内存；
        5. 诊断写进 `pagination_diagnostic`，与游标通道同一个键名，诊断面板无需分叉。
        """
        diagnostic: dict[str, Any] = {
            "pagination_kind": "link-header",
            "pages_seen": request_result.request.depth + 1,
        }
        request_result.meta["pagination_diagnostic"] = diagnostic
        rel = str(pagination.get("rel") or "next").strip().lower()
        header_value = _header_value(request_result.headers, "link")
        diagnostic["link_rel"] = rel
        if not header_value:
            diagnostic["stop_reason"] = "no_link_header"
            return []
        relations = _parse_link_header(header_value)
        target = relations.get(rel, "")
        if not target:
            # ★ 与「没有下一页」是同一条判据：Link 头存在但没有声明的 rel ⇒ 遍历结束。
            diagnostic["stop_reason"] = "no_matching_rel"
            return []
        url = canonicalize_url(request_result.final_url, target)
        if not url:
            diagnostic["stop_reason"] = "invalid_next_url"
            raise ValueError(f"Link 头的 rel={rel} 不是可用的 http(s) 地址: {target!r}")
        child = CrawlRequest(
            url, method=request_result.request.method, headers=dict(request_result.request.headers),
            body=request_result.request.body, kind=request_result.request.kind,
            render=request_result.request.render, priority=request_result.request.priority,
            depth=request_result.request.depth + 1, parent_url=request_result.final_url,
            meta={**request_result.request.meta, "_api_pagination_generated": True},
        )
        seen = list(request_result.request.meta.get("_api_pagination_seen", []))
        if request_result.request.fingerprint not in seen:
            seen.append(request_result.request.fingerprint)
        if child.fingerprint in seen:
            diagnostic["stop_reason"] = "repeated_continuation"
            raise ValueError("Link 头返回了已访问过的下一页；不能确认已完整遍历")
        if len(seen) >= 2000:
            diagnostic["stop_reason"] = "pagination_history_limit"
            raise ValueError("分页跟踪达到上限；不能确认已完整遍历")
        child.meta["_api_pagination_seen"] = seen
        diagnostic["stop_reason"] = "next_request_generated"
        diagnostic["next_request_sha256"] = child.fingerprint
        return [child]

    def _discover_api_next(self, result: FetchResult) -> list[CrawlRequest]:
        pagination = self.source.get("pagination", {})
        if _is_link_header_pagination(pagination):
            return self._discover_link_header_next(result, pagination)
        next_path = pagination.get("next_path")
        if not next_path:
            return []
        diagnostic: dict[str, Any] = {"pagination_kind": "cursor", "pages_seen": result.request.depth + 1}
        result.meta["pagination_diagnostic"] = diagnostic
        parameter = str(pagination.get("parameter", "")).strip()
        current = urllib.parse.parse_qs(urllib.parse.urlsplit(result.request.url).query).get(parameter, [])
        diagnostic["cursor_sha256"] = hashlib.sha256(json.dumps(current).encode()).hexdigest()
        try:
            values = json_path(json.loads(decode_body(result)), str(next_path))
        except (ValueError, TypeError):
            diagnostic["stop_reason"] = "invalid_pagination_response"
            return []
        if not values or values[0] is None or values[0] == "" or values[0] is False:
            diagnostic["stop_reason"] = "no_next_value"
            return []
        if type(values[0]) not in {str, int, float}:
            diagnostic["stop_reason"] = "unsupported_cursor_type"
            raise ValueError("下一页游标必须是标量；不能确认已完整遍历")
        next_value = str(values[0])
        diagnostic["next_cursor_sha256"] = hashlib.sha256(json.dumps(values[0]).encode()).hexdigest()
        url = (_replace_query(result.request.url, {parameter: next_value}) if parameter
               else canonicalize_url(result.final_url, next_value) or "")
        if not url:
            diagnostic["stop_reason"] = "invalid_next_url"
            raise ValueError("下一页地址无效；不能确认已完整遍历")
        child = CrawlRequest(
            url, method=result.request.method, headers=dict(result.request.headers),
            body=result.request.body, kind=result.request.kind, render=result.request.render,
            priority=result.request.priority, depth=result.request.depth + 1,
            parent_url=result.final_url,
            meta={**result.request.meta, "_api_pagination_generated": True},
        )
        seen = list(result.request.meta.get("_api_pagination_seen", []))
        if result.request.fingerprint not in seen:
            seen.append(result.request.fingerprint)
        if child.fingerprint in seen:
            diagnostic["stop_reason"] = "repeated_continuation"
            raise ValueError("分页重复返回已访问的游标/地址；不能确认已完整遍历")
        if len(seen) >= 2000:
            diagnostic["stop_reason"] = "pagination_history_limit"
            raise ValueError("分页跟踪达到上限；不能确认已完整遍历")
        child.meta["_api_pagination_seen"] = seen
        diagnostic["stop_reason"] = "next_request_generated"
        diagnostic["next_request_sha256"] = child.fingerprint
        return [child]


def _link_parts(value: str, delimiter: str) -> list[str]:
    """Split an HTTP Link field only outside URI references and quoted strings."""
    parts: list[str] = []
    start = 0
    quoted = in_target = escaped = False
    for index, ch in enumerate(value):
        if escaped:
            escaped = False
        elif quoted:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                quoted = False
        elif in_target:
            if ch == ">":
                in_target = False
        elif ch == '"':
            quoted = True
        elif ch == "<":
            in_target = True
        elif ch == delimiter:
            parts.append(value[start:index])
            start = index + 1
    return [*parts, value[start:]]


def _parse_link_header(value: str) -> dict[str, str]:
    """Map each relation to its first target, ignoring unrelated parameters."""
    relations: dict[str, str] = {}
    for segment in _link_parts(value or "", ","):
        target, *params = _link_parts(segment, ";")
        match = re.fullmatch(r"\s*<([^<>]+)>\s*", target)
        if not match:
            continue
        for param in params:
            name, equals, raw = param.strip().partition("=")
            if not equals or name.strip().casefold() != "rel":
                continue
            raw = raw.strip()
            if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
                raw = re.sub(r"\\(.)", r"\1", raw[1:-1])
            for rel in raw.casefold().split():
                relations.setdefault(rel, match.group(1).strip())
            break
    return relations


#: **纯归因**查询参数：只用于统计来源，不参与内容选择。
#:
#: ★ 名单与 `quality.dupe_filter._TRACKING_PARAMS` **刻意不同**，不是漏同步：
#: 那一份用于「取值归一」（宽一点无害 —— 值已经拿到了，剥掉只是让 URL 好看）；
#: 这一份用于**决定要不要抓**，剥错了会抓到**另一个页面**。
#: 所以只收纯归因的那几个（`utm_*` / `gclid` / `fbclid` / `msclkid` / `yclid` …）；
#: `ref` / `from` / `source` / `spm` 在部分站点上确实参与内容选择，**不纳入**。
_ATTRIBUTION_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "utm_id", "utm_name", "utm_cid", "utm_reader", "utm_referrer", "utm_social",
    "gclid", "gclsrc", "dclid", "fbclid", "msclkid", "yclid", "twclid",
    "igshid", "mc_cid", "mc_eid", "_hsenc", "_hsmi",
})


def _strip_attribution(url: str, extra: frozenset[str] = frozenset()) -> str:
    """剥掉纯归因查询参数；**其余参数与顺序原样保留**（不排序、不改写）。

    Args:
        url: 待处理地址。
        extra: 调用方额外指定要剥的参数名（小写）。来自
            `crawl.strip_extra_params` —— 用于"这个站点上某个参数确实只是追踪"
            这类**站点级知识**。默认空 ⇒ 行为与 `_ATTRIBUTION_PARAMS` 一致。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    if not parts.query:
        return url
    # ★ 合并两个来源：内置的纯归因名单 + 维护者按站点补充的名单。
    #   两者都**只增不减**：内置的那些在已核实的站点上是安全的，
    #   而"某个参数其实参与内容选择"的反例只能由**不加入**来避免，
    #   不能由"运行时判断"来做（那会变成不可复现的行为）。
    blocked = _ATTRIBUTION_PARAMS | extra
    pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    kept = [(key, value) for key, value in pairs if key.casefold() not in blocked]
    if len(kept) == len(pairs):
        return url
    query = urllib.parse.urlencode(kept)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _header_value(headers: Any, name: str) -> str:
    """按名字取响应头（大小写不敏感）。缺失返回空串。"""
    if not isinstance(headers, Mapping):
        return ""
    wanted = name.strip().lower()
    for key, value in headers.items():
        if str(key).strip().lower() == wanted:
            return str(value or "")
    return ""


def _is_link_header_pagination(pagination: Any) -> bool:
    """该分页配置是否按响应头 `Link: rel="next"` 翻页。

    判定只看**显式声明**：`type` 是 `link-header` / `link` / `link_header`。
    ★ 不按「有没有 Link 头」动态判定 —— 那会让同一份配置在不同站点上行为不同，
    而分页语义必须是配置说了算（否则"少抓了几页"永远无法复现）。
    """
    if not isinstance(pagination, Mapping):
        return False
    return str(pagination.get("type") or "").strip().lower() in {"link-header", "link", "link_header"}


#: sitemap 允许的最大解压体积。sitemaps.org 规定单文件解压后不超过 50 MB；
#: 这里取同一个数字，既符合规范又挡住 zip-bomb。
_SITEMAP_MAX_DECOMPRESSED = 50 * 1024 * 1024

#: `.gz` 扩展名 / gzip 魔数 —— 两者任一成立就按 gzip 处理。
#: ★ 用**魔数**而不只看扩展名：站点常把 `sitemap.xml.gz` 的内容以
#:   `application/octet-stream` 直接返回，扩展名也可能被 CDN 去掉。
_GZIP_MAGIC = b"\x1f\x8b"


def _xml_payload(result: FetchResult) -> bytes:
    """取出可解析的 XML 字节 —— **透明处理 gzip 压缩的 sitemap**。

## 为什么必须支持

sitemaps.org 明确允许 `sitemap.xml.gz`（大站的地图动辄几十 MB，gzip 是标准做法）。
实测 2026-11-27 一个 `sitemap.xml.gz` 返回 `[]` —— 也就是说：

* `templates/protocols/sitemap` 模板对这类站点**一条 URL 都发现不了**；
* 而它既不报错也不告警，用户只会觉得"这个站没内容"。

## 安全边界

* 解压**限流**（`_SITEMAP_MAX_DECOMPRESSED`，与 sitemaps.org 的 50 MB 上限一致）：
  压缩炸弹会在这里被拒绝，而不是把内存吃光；
* 解压后仍走 `defusedxml`（禁 DTD / 外部实体），XXE 防护不因解压而失效；
* 解压失败**返回原始字节**让后续解析自然失败 —— 不静默猜测。
"""
    body = result.body
    if not body:
        return body
    # ★ 2026-11-27 实测缺陷：`<?xml ...?>` 前面**多一个换行或 BOM** 就会让 Expat 报
    #   「XML or text declaration not at start of entity」⇒ 整个 sitemap 解析失败 ⇒
    #   返回 [] ⇒ 用户看到"这个站没内容"。
    #
    #   真实站点真的这么发：web-scraping.dev 的 sitemap.xml 第一个字节就是 `\n`。
    #   规范要求声明在文件最开头，但**我们能容忍的就不该让用户承担**——
    #   这里去掉开头的空白与 UTF-8 BOM，其余字节原样交给 defusedxml。
    body = body.lstrip(b"\xef\xbb\xbf").lstrip()
    is_gzip = body[:2] == _GZIP_MAGIC or str(result.final_url).casefold().endswith(".gz")
    if not is_gzip:
        return body
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as handle:
            # 多读 1 字节用于判断"是否超限"，避免先解压再测量
            payload = handle.read(_SITEMAP_MAX_DECOMPRESSED + 1)
    except (OSError, EOFError, zlib.error):
        LOGGER.warning("sitemap 声称为 gzip 但解压失败，按原始字节继续: %s", result.final_url)
        return body
    if len(payload) > _SITEMAP_MAX_DECOMPRESSED:
        LOGGER.warning("sitemap 解压后超过上限（%d 字节），已拒绝: %s", _SITEMAP_MAX_DECOMPRESSED, result.final_url)
        return b""
    return payload


def _with_query(url: str, params: dict[str, Any]) -> str:
    parts = urllib.parse.urlsplit(url)
    current = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    current.extend((str(k), str(item)) for k, value in params.items() for item in (value if isinstance(value, list) else [value]))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(current), parts.fragment))


def _replace_query(url: str, params: dict[str, Any]) -> str:
    """替换指定查询参数，同时保留其它参数、重复值和片段。"""
    parts = urllib.parse.urlsplit(url)
    replacing = {str(key) for key in params}
    current = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if key not in replacing
    ]
    current.extend(
        (str(key), str(item))
        for key, value in params.items()
        for item in (value if isinstance(value, list) else [value])
    )
    query = urllib.parse.urlencode(current)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def register(registry) -> None:
    for name in GENERIC_SOURCE_KINDS:
        registry.register_source(name, GenericSource)
