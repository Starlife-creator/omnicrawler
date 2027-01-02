from __future__ import annotations

import logging
import re
from collections.abc import Callable, Sequence
from functools import partial
from typing import Any

from ..core.collection_contract import checked_collection_root, collection_reference, collection_root_literal
from ..core.config import AppConfig
from ..core.errors import CollectionContractMismatchError

#: 引擎**不支持**的 JSONPath 语法 —— 登记表与判定函数都在叶子模块里。
#:
#: ★ 2026-11-28：移到 `core/json_path_syntax.py`，因为**配置校验**
#:   （`core/config.py`）也要用同一份判定，而它不该为此拉进 bs4 / lxml。
#:   这里 re-export，既有引用（`_reject_unsupported_json_path`）不变 ——
#:   两个消费者读的是同一份登记表，不会「校验说行、运行时说不行」。
from ..core.json_path_syntax import (
    UNSUPPORTED_JSON_PATH_SYNTAX as _UNSUPPORTED_JSON_PATH_SYNTAX,  # noqa: F401 - re-export（配置校验读同一份）
)
from ..core.json_path_syntax import Segment
from ..core.json_path_syntax import (
    reject_unsupported_json_path as _reject_unsupported_json_path,  # noqa: F401 - re-export（配置校验读同一份）
)
from ..core.json_path_syntax import split_path as _split_path
from ..core.models import HTML_FALLBACK_TEXT_LIMIT, ExtractedRecord, FetchResult, ProcessResult
from ..core.safe_data import safe_json_loads, safe_regex_search
from ..core.utils import absolutize_resource_url
from .html_tools import (
    document_base_url,
    node_attr,
    node_markup,
    node_text,
    parse_html_shared,
    select_nodes,
)

LOGGER = logging.getLogger(__name__)

#: 「这个字段取的是**资源地址**」的确定性信号之一：**属性名**。
#: ★ 刻意**不用字段名**判断 —— 走查里就有 `链接文本: 2015`（锚文字），
#: 按名字把 `链接/地址` 一律当归一对象，会把 `2015` 拼成 `https://site/2015`。
_URL_ATTRS = frozenset({
    "href", "src", "data-src", "data-original", "data-url", "data-href", "data-image",
    "poster", "action", "formaction", "cite", "longdesc", "download",
})

#: 信号之二：**路径 / 属性键的叶子名**（JSON 字段路径、meta 属性名）。
_URL_KEY_NAMES = frozenset({
    "url", "uri", "link", "href", "src", "image", "images", "thumbnail", "picture",
    "photo", "avatar", "logo", "icon", "cover", "poster", "permalink", "canonical",
    "video", "audio", "attachment", "contenturl", "imageurl", "image_url", "video_url",
    "profile_image", "preview",
})


def _address_rule_kind(rule: Any, *, key_path: str = "") -> str:
    """这条规则的取值是不是「资源地址」？返回 ``""`` / ``"attr"`` / ``"key"``。

    ★ **`attr` 优先且互斥**：规则里写了 ``attr`` 就以它为准 —— 写了 ``attr: title``
    却因为字段路径叫 `image` 去当归一，那是**把两套信号混着用**，两边都不可信。
    """
    if isinstance(rule, dict):
        attr = str(rule.get("attr", "") or "").strip().casefold()
        if attr:
            return "attr" if attr in _URL_ATTRS else ""
    leaf = str(key_path).rsplit(".", 1)[-1].casefold() if key_path else ""
    return "key" if leaf in _URL_KEY_NAMES else ""


def _absolutize_value(value: Any, base_url: str) -> tuple[Any, Any]:
    """把取值补成绝对 URL；返回 ``(新值, 原值)``，**无改动时原值为 ``None``**。

    - 字符串：单值归一；
    - 列表（``all: true`` 或数组字段）：逐项归一，任一项变了才整体算"改过"；
    - 其它类型：原样返回。
    """
    if not base_url:
        return value, None
    if isinstance(value, list):
        rewritten = list(value)
        changed = False
        for index, item in enumerate(rewritten):
            absolute = absolutize_resource_url(base_url, item) if isinstance(item, str) else None
            if absolute and absolute != item:
                rewritten[index] = absolute
                changed = True
        return (rewritten, value) if changed else (value, None)
    if isinstance(value, str):
        absolute = absolutize_resource_url(base_url, value)
        if absolute and absolute != value:
            return absolute, value
    return value, None


def _with_absolutized_value(
    value: Any, trace: dict[str, Any], *, kind: str, base_url: str
) -> tuple[Any, dict[str, Any]]:
    """字段取值的**统一出口**：是资源地址就补成绝对 URL，并把**原值留在证据里**。

    ★ 归一放在**取值这一处**（`_apply_rule` / `_apply_xpath_rule` / `_structured_rule`
    都经此出口），而**不是**放在 `HTMLProcessor` —— `services/replay.py` 也会调
    `_apply_rule` 重放字段，只在 processor 里归一会让**重放值与运行值不一致**
    （"两处口径不许漂移"）。
    """
    if not kind or not base_url:
        return value, trace
    absolute, original = _absolutize_value(value, base_url)
    if original is None:
        return value, trace
    return absolute, {**trace, "clean_value": absolute, "absolutized_from": original}


def _apply_value_map(value: str, mapping: dict[str, Any]) -> tuple[Any, str | None]:
    """按规则的 ``value_map`` 把取值映射成目标值；返回 ``(新值, 原值或 None)``。

    匹配顺序：**整体值**优先（去首尾空白、大小写不敏感），其次**逐 token**
    —— ``attr: class`` 取到的是 ``"star-rating Three"``，值藏在其中一个 token 里。

    ★ **没命中就原样返回**（不猜、不丢）。页面出现词表外的取值时，用户看到的是原始值
      （据此可以扩表），而不是一个假数字或一列空值。
    ★ 映射结果**保留用户写的类型**（`{Three: 3}` 给的就是整数 3）——
      用户写的是数字就用数字，别替他降级成字符串。
    """
    text = value.strip()
    if not text:
        return value, None
    for key, mapped in mapping.items():
        if str(key).strip().casefold() == text.casefold():
            return mapped, value
    for token in text.split():
        for key, mapped in mapping.items():
            if str(key).strip().casefold() == token.casefold():
                return mapped, value
    return value, None


def _map_rule_values(values: list[Any], rule: Any) -> tuple[list[Any], list[str]]:
    """对整批取值套用 ``value_map``；返回 ``(新取值, 被改写的原值列表)``。"""
    mapping = rule.get("value_map") if isinstance(rule, dict) else None
    if not isinstance(mapping, dict) or not mapping:
        return values, []
    mapped_values: list[Any] = []
    origins: list[str] = []
    for item in values:
        if isinstance(item, str):
            mapped, original = _apply_value_map(item, mapping)
            if original is not None:
                origins.append(original)
                mapped_values.append(mapped)
                continue
        mapped_values.append(item)
    return mapped_values, origins


_META_CHARSET = re.compile(rb"<meta[^>]+charset\s*=\s*['\"]?\s*([A-Za-z0-9._-]+)", re.I)


def decode_body(result: FetchResult) -> str:
    body = result.body
    charset = result.charset
    if charset:
        try:
            return body.decode(charset)
        except (UnicodeDecodeError, LookupError):
            pass
    for bom, encoding in ((b"\xef\xbb\xbf", "utf-8-sig"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16")):
        if body.startswith(bom):
            try:
                return body.decode(encoding)
            except (UnicodeDecodeError, LookupError):
                pass
    meta = _META_CHARSET.search(body[:4096])
    if meta:
        try:
            return body.decode(meta.group(1).decode("ascii"))
        except (UnicodeDecodeError, LookupError, UnicodeEncodeError):
            pass
    try:
        from ..core.encoding import detect_encoding

        detected = detect_encoding(body, fallback="")
        if detected:
            try:
                return body.decode(detected)
            except (UnicodeDecodeError, LookupError):
                pass
    except (ImportError, ValueError):
        pass
    for candidate in ("utf-8", "gb18030", "latin-1"):
        try:
            return body.decode(candidate)
        except (UnicodeDecodeError, LookupError):
            continue
    return body.decode("utf-8", errors="replace")


def _structured_metadata(document: Any, result: FetchResult, text: str = "") -> dict[str, Any]:
    jsonld: list[Any] = []
    for node in select_nodes(document, 'script[type="application/ld+json"]'):
        raw = node_text(node).strip()
        if not raw:
            continue
        value = safe_json_loads(raw)
        if value is None:
            continue
        if isinstance(value, list):
            jsonld.extend(value)
        else:
            jsonld.append(value)

    open_graph: dict[str, str] = {}
    twitter: dict[str, str] = {}
    meta: dict[str, str] = {}
    for node in select_nodes(document, "meta[property], meta[name]"):
        key = (node_attr(node, "property") or node_attr(node, "name") or "").strip()
        value = node_attr(node, "content")
        if not key or value is None:
            continue
        lowered = key.casefold()
        meta[key] = value
        meta[lowered] = value
        if lowered.startswith("og:"):
            open_graph[lowered[3:]] = value
        elif lowered.startswith("twitter:"):
            twitter[lowered[8:]] = value
    browser_responses = result.meta.get("api_responses", [])
    if not isinstance(browser_responses, list):
        browser_responses = []
    # 2026-11-27：内嵌 SSR 数据（__NEXT_DATA__ / __NUXT__ / __INITIAL_STATE__…）
    # 单独成桶，来源名就叫 embedded_json —— 与 jsonld 平级、互不覆盖。
    from .embedded_json import extract_embedded_payloads

    embedded = [
        {"source": item.source, "json": item.payload}
        for item in extract_embedded_payloads(text)
    ]
    return {
        "jsonld": jsonld, "open_graph": open_graph, "twitter": twitter, "meta": meta,
        "browser_responses": browser_responses, "embedded_json": embedded,
    }


#: 这些 source 的值是**文档级**的：描述整页（或整页对应的那一个实体），
#: 不是「列表里某一条」。
#:
#: ★ 2026-11-27：此前它们被当作普通字段塞进列表行，于是**每一行都拿到同一个值**。
#:   实测（thunderbit.com）：列表 30 行，加了 jsonld_path 之后，
#:   30 行的「定价」全是 "Free" —— 那不是「这条工具免费」，是「整页那个产品免费」。
#:   技术上叫广播，数据上是**假数据**，而且完全看不出来。
_DOCUMENT_LEVEL_SOURCES = frozenset(
    {"jsonld", "opengraph", "open_graph", "twitter", "meta",
     "browser_response", "network_response", "api_response",
     # 2026-11-27：内嵌 SSR 载荷（__NEXT_DATA__ 之类）描述的是**整页**的那份数据，
     # 不是列表某一行 —— 与 jsonld 同族，必须走文档级、不许广播到每一行。
     "embedded_json"}
)


def is_document_level_rule(rule: Any) -> bool:
    """这条字段规则取的是**整页级**信息吗（而非列表某一条）？

    判据与 `_structured_rule` 的入口完全一致，避免"判断说文档级、取值却按 item"
    这种两处不一致 —— 那种不一致正是广播问题的成因。
    """
    if not isinstance(rule, dict):
        return False
    if rule.get("jsonld_path") is not None:
        return True
    source = str(rule.get("source", "")).casefold().replace("-", "_")
    return source in _DOCUMENT_LEVEL_SOURCES

def _structured_rule(
    field_name: str,
    rule: Any,
    structured: dict[str, Any],
    *,
    base_url: str = "",
) -> tuple[bool, Any, dict[str, Any]]:
    if not isinstance(rule, dict):
        return False, None, {}
    source = str(rule.get("source", "")).casefold().replace("-", "_")
    if rule.get("jsonld_path") is not None:
        source = "jsonld"
    if source == "jsonld":
        path = str(rule.get("jsonld_path", rule.get("path", field_name)))
        jsonld_values: list[Any] = []
        for item in structured["jsonld"]:
            jsonld_values.extend(json_path(item, path))
        value: Any = jsonld_values if rule.get("all") else (
            jsonld_values[0] if jsonld_values else rule.get("default")
        )
        jsonld_trace = {
            "source": "jsonld", "path": path, "matches": len(jsonld_values),
            "raw_value": jsonld_values[0] if jsonld_values else None, "clean_value": value,
            "rule": dict(rule), "confidence": 1.0 if jsonld_values else 0.0,
        }
        value, jsonld_trace = _with_absolutized_value(
            value, jsonld_trace, kind=_address_rule_kind(rule, key_path=path), base_url=base_url
        )
        return True, value, jsonld_trace
    if source in {"opengraph", "open_graph", "twitter", "meta"}:
        bucket = "open_graph" if source in {"opengraph", "open_graph"} else source
        key = str(rule.get("property", rule.get("path", field_name)))
        normalized = key.casefold()
        if bucket == "open_graph" and normalized.startswith("og:"):
            normalized = normalized[3:]
        if bucket == "twitter" and normalized.startswith("twitter:"):
            normalized = normalized[8:]
        mapping = structured[bucket]
        value = mapping.get(normalized) if bucket != "meta" else (
            mapping.get(key) or mapping.get(normalized)
        )
        if value is None:
            value = rule.get("default")
        meta_trace = {
            "source": bucket, "path": key, "matches": int(value is not None),
            "raw_value": value, "clean_value": value, "rule": dict(rule),
            "confidence": 1.0 if value is not None else 0.0,
        }
        # 这里的 `key` 就是**取值时用的那个 meta 键**（未显式声明 property/path 时才退回字段名）
        # —— 取值来源本身就带地址语义，不是"按字段名猜"。
        value, meta_trace = _with_absolutized_value(
            value, meta_trace, kind=_address_rule_kind(rule, key_path=key), base_url=base_url
        )
        return True, value, meta_trace
    if source == "embedded_json":
        # 2026-11-27：从页面内嵌的 SSR 载荷里取值（__NEXT_DATA__ / __NUXT__ 等）。
        # 与 jsonld 的差别：那个取的是"给搜索引擎的整页描述"，这个取的是"页面自己的业务数据"。
        path = str(rule.get("path", rule.get("jsonld_path", field_name)))
        source_pattern = str(rule.get("source_pattern", ""))
        embedded_values: list[Any] = []
        embedded_sources: list[str] = []
        for block in structured.get("embedded_json", []):
            if not isinstance(block, dict):
                continue
            block_name = str(block.get("source", ""))
            if source_pattern and not re.search(source_pattern, block_name):
                continue
            matched = json_path(block.get("json"), path)
            embedded_values.extend(matched)
            embedded_sources.extend([block_name] * len(matched))
        value = embedded_values if rule.get("all") else (
            embedded_values[0] if embedded_values else rule.get("default")
        )
        embedded_trace = {
            "source": "embedded_json", "path": path,
            "block": embedded_sources[0] if embedded_sources else None,
            "matches": len(embedded_values),
            "raw_value": embedded_values[0] if embedded_values else None,
            "clean_value": value, "rule": dict(rule),
            "confidence": 1.0 if embedded_values else 0.0,
        }
        value, embedded_trace = _with_absolutized_value(
            value, embedded_trace, kind=_address_rule_kind(rule, key_path=path),
            base_url=base_url,
        )
        return True, value, embedded_trace
    if source in {"browser_response", "network_response", "api_response"}:
        path = str(rule.get("path", "$"))
        url_pattern = str(rule.get("url_pattern", ""))
        response_values: list[Any] = []
        sources: list[str] = []
        for response in structured["browser_responses"]:
            if not isinstance(response, dict):
                continue
            response_url = str(response.get("url", ""))
            if url_pattern and not re.search(url_pattern, response_url):
                continue
            payload = response.get("json", response.get("text"))
            if payload is None:
                continue
            matched = json_path(payload, path) if not isinstance(payload, str) else (
                [payload] if path in {"", "$", "."} else []
            )
            response_values.extend(matched)
            sources.extend([response_url] * len(matched))
        value = response_values if rule.get("all") else (
            response_values[0] if response_values else rule.get("default")
        )
        response_trace = {
            "source": "browser_response", "path": path, "response_url": sources[0] if sources else None,
            "matches": len(response_values), "raw_value": response_values[0] if response_values else None,
            "clean_value": value, "rule": dict(rule), "confidence": 1.0 if response_values else 0.0,
        }
        value, response_trace = _with_absolutized_value(
            value, response_trace, kind=_address_rule_kind(rule, key_path=path), base_url=base_url
        )
        return True, value, response_trace
    return False, None, {}


def _apply_xpath_rule(
    context: Any, rule: dict[str, Any], *, base_url: str = ""
) -> tuple[Any, dict[str, Any]]:
    try:
        from lxml import html as lxml_html
    except ImportError as exc:
        raise RuntimeError(
            "XPath extraction requires lxml; install omnicrawler-platform[html]"
        ) from exc
    xpath = str(rule.get("xpath", ""))
    if len(xpath) > 4000:
        raise ValueError("XPath 表达式过长，拒绝执行以防止 DoS")
    root = lxml_html.fromstring(node_markup(context))
    nodes = root.xpath(xpath)
    values: list[str] = []
    raw_values: list[str] = []
    for node in nodes:
        if hasattr(node, "get") and rule.get("attr"):
            node_value = node.get(str(rule["attr"]))
        elif hasattr(node, "text_content"):
            node_value = node.text_content()
        else:
            node_value = node
        if node_value is None:
            continue
        raw_values.append(str(node_value)[:2000])
        cleaned = str(node_value).strip()
        regex = rule.get("regex")
        if regex:
            # S2.5.14：safe_regex_search 防病态正则卡死；group 越界防护
            match = safe_regex_search(str(regex), cleaned, flags=re.S)
            if not match:
                continue
            group = rule.get("group", "value" if "value" in match.groupdict() else 1 if match.lastindex else 0)
            try:
                cleaned = str(match.group(group)).strip()
            except (IndexError, re.error):
                continue
        for transform in rule.get("transforms", []):
            name = str(transform).casefold()
            if name == "normalize_space":
                cleaned = re.sub(r"\s+", " ", cleaned).strip()
            elif name == "lower":
                cleaned = cleaned.lower()
            elif name == "upper":
                cleaned = cleaned.upper()
            elif name == "strip":
                cleaned = cleaned.strip()
        if cleaned:
            values.append(cleaned)
    values, mapped_origins = _map_rule_values(values, rule)
    if rule.get("all"):
        result_value: Any = (
            str(rule.get("join", " | ")).join(values) if rule.get("join") is not None else values
        )
    else:
        result_value = values[0] if values else rule.get("default")
    trace = {
        "xpath": xpath, "matches": len(nodes), "raw_value": raw_values[0] if raw_values else None,
        "clean_value": result_value, "rule": dict(rule), "confidence": 1.0 if values else 0.0,
    }
    if mapped_origins:
        trace["mapped_from"] = (
            mapped_origins[0] if len(mapped_origins) == 1 else list(mapped_origins)
        )
    return _with_absolutized_value(
        result_value, trace, kind=_address_rule_kind(rule), base_url=base_url
    )


def _apply_rule(
    context: Any, rule: Any, *, base_url: str = ""
) -> tuple[Any, dict[str, Any]]:
    if isinstance(rule, str):
        rule = {"selector": rule}
    if not isinstance(rule, dict):
        return rule, {}
    if rule.get("xpath"):
        return _apply_xpath_rule(context, rule, base_url=base_url)
    candidates = rule.get("selectors")
    if isinstance(candidates, list):
        traces: list[dict[str, Any]] = []
        for index, candidate in enumerate(candidates):
            candidate_rule = dict(rule)
            candidate_rule.pop("selectors", None)
            if isinstance(candidate, str):
                candidate_rule["selector"] = candidate
            elif isinstance(candidate, dict):
                candidate_rule.update(candidate)
            else:
                continue
            value, trace = _apply_rule(context, candidate_rule, base_url=base_url)
            traces.append(trace)
            if value is not None and value != "" and value != []:
                return value, {"candidate": index, "attempts": traces, **trace}
        return rule.get("default"), {"candidate": None, "attempts": traces}
    selector = str(rule.get("selector", ""))
    nodes = select_nodes(context, selector) if selector else [context]
    values: list[Any] = []
    raw_values: list[str] = []
    child_selector = str(rule.get("count_selector") or "")
    for node in nodes:
        if child_selector:
            # 2026-11-26：有些"字段"的值是**子元素个数**而不是文本。
            # 实测 web-scraping.dev/reviews：评分渲染成 N 个 <svg>，
            # 页面上没有任何 "4 星" 文本。数不出来就只能整列缺席。
            try:
                value = len(select_nodes(node, child_selector))
            except Exception:  # noqa: BLE001 - 选择器异常按"取不到"处理
                value = None
        else:
            value = node_attr(node, str(rule["attr"])) if rule.get("attr") else node_text(node)
        if value is None:
            continue
        raw_values.append(str(value)[:2000])
        regex = rule.get("regex")
        if regex:
            # S2.5.14：safe_regex_search 防病态正则卡死；group 越界防护
            match = safe_regex_search(str(regex), str(value), flags=re.S)
            if not match:
                continue
            group = rule.get("group", "value" if "value" in match.groupdict() else 1 if match.lastindex else 0)
            try:
                value = match.group(group)
            except (IndexError, re.error):
                continue
        value = str(value).strip()
        for transform in rule.get("transforms", []):
            name = str(transform).lower()
            if name == "strip":
                value = value.strip()
            elif name == "normalize_space":
                value = re.sub(r"\s+", " ", value).strip()
            elif name == "lower":
                value = value.lower()
            elif name == "upper":
                value = value.upper()
        if value != "":
            values.append(value)

    # 走查 R3.6：值写在 class 名里时取到的是 `star-rating Three` ⇒ 由 value_map 翻成数字。
    # 放在 transform 之后、选择之前，逐值映射。
    values, mapped_origins = _map_rule_values(values, rule)

    if rule.get("all"):
        value = str(rule.get("join", " | ")).join(map(str, values)) if rule.get("join") is not None else values
    else:
        value = values[0] if values else rule.get("default")
    trace = {
        "selector": selector,
        "matches": len(nodes),
        "raw_value": raw_values[0] if raw_values else None,
        "clean_value": value,
        "rule": {
            key: rule[key]
            for key in ("selector", "attr", "regex", "group", "transforms", "default", "all", "join")
            if key in rule
        },
        "confidence": 1.0 if values else 0.0,
    }
    if mapped_origins:
        # ★ 被映射过的值必须**可见**（与 `absolutized_from` 同一条纪律）：
        #   `Three` 变成 `3` 之后，用户仍要能看出这个数字是从哪来的。
        trace["mapped_from"] = (
            mapped_origins[0] if len(mapped_origins) == 1 else list(mapped_origins)
        )
    return _with_absolutized_value(
        value, trace, kind=_address_rule_kind(rule), base_url=base_url
    )


def is_embedded_relative_rule(rule: Any) -> bool:
    """这条字段规则是不是"从**当前记录**里按 JSONPath 取值"（内嵌数据链路）。

    ★ 与 `is_document_level_rule` 的分工要说清：两者都从内嵌载荷取值，但**粒度**不同 ——
      * 本函数判的是「这条记录自己的字段」：路径相对 `item`，每条记录各取各的；
      * `is_document_level_rule` 判的是「整页那一份数据」：只取一次，单独成一条 document 记录。

      判据是 `record_level: true`：生成器写它，人工也能写。默认**不是**记录级 ——
      "内嵌数据"在用户心里首先是"整页的那份数据"，默认广播给每一行正是踩过的坑。
    """
    if not isinstance(rule, dict):
        return False
    source = str(rule.get("source", "")).casefold().replace("-", "_")
    return source == "embedded_json" and bool(rule.get("record_level"))


def _embedded_value(
    item: Any, rule: dict[str, Any], *, base_url: str = ""
) -> tuple[Any, dict[str, Any]]:
    """按规则从**当前记录**取值（内嵌数据链路）。

    ★ 取值语义与 `JSONProcessor` 完全一致：字段 path 是**相对记录**的 JSONPath。
      这里刻意不碰 `structured` —— 那份是整页载荷，用它取字段就成了广播
      （30 行拿到同一个值的假数据，本项目已经踩过一次）。
    """
    path = str(rule.get("path", ""))
    values = json_path(item, path) if path else [item]
    value: Any = values if rule.get("all") else (values[0] if values else rule.get("default"))
    trace = {
        "source": "embedded_json",
        "path": path,
        "matches": len(values),
        "raw_value": values[0] if values else None,
        "clean_value": value,
        "rule": dict(rule),
        "confidence": 1.0 if values else 0.0,
    }
    return _with_absolutized_value(
        value, trace, kind=_address_rule_kind(rule, key_path=path), base_url=base_url
    )


def _embedded_items(spec: dict[str, Any], structured: dict[str, Any]) -> list[Any]:
    """按 ``extract.embedded_json`` 的规格，从页面内嵌载荷里取出记录集合。

    ``spec`` 两个键：

    * ``source`` —— 用哪一块（``script#__NEXT_DATA__`` 这种）；空表示"取能取到最多的那块"；
    * ``item_path`` —— 载荷内的 JSONPath，与 ``JSONProcessor`` 的 ``item_path`` 同义。

    ★ 取不到时返回 ``[]`` 而不是抛错：一块脚本可能只在部分页面上存在（例如某些
      路由不注入 SSR 数据），让"这一页没有"表现为 0 条记录，比整次运行失败更符合预期。
    """
    blocks = structured.get("embedded_json") or []
    if not isinstance(blocks, list):
        return []
    source_pattern = str(spec.get("source", "") or "")
    path = str(spec.get("item_path", "$") or "$")
    best: list[Any] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if source_pattern and str(block.get("source", "")) != source_pattern:
            continue
        values = json_path(block.get("json"), path)
        if len(values) > len(best):
            best = values
    return best


class HTMLProcessor:
    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def process(self, result: FetchResult) -> ProcessResult:
        text = decode_body(result)
        # ★ 2026-11-27：用**共享**解析（只读契约）—— 同一页随后还要被链接发现解析一次，
        #   而 HTML 解析占单页 CPU 的 43%–60%。这里只读不改（改树的是 change_detector 那条路径）。
        document = parse_html_shared(text)
        base_url = document_base_url(document, result.final_url)
        structured = _structured_metadata(document, result, text)
        extract = self.config.section("extract")
        item_selector = str(extract.get("item_selector", ""))
        empty_selector = collection_reference(extract)
        # B-P2-1：坏 item_selector 不中断整页提取，回退整文档并留告警。
        try:
            items = select_nodes(document, item_selector) if item_selector else [document]
        except Exception as exc:  # noqa: BLE001 - 选择器语法异常按页面降级处理
            if empty_selector is not None:
                raise ValueError("列表记录选择器无法执行，不能确认空列表") from exc
            LOGGER.warning("item_selector 选择器执行失败，回退整文档提取: %s: %s",
                           type(exc).__name__, exc)
            items = [document]
        if empty_selector is not None:
            marked_empty = bool(select_nodes(document, empty_selector))
            if not items and not marked_empty:
                raise ValueError("没有匹配记录，也没有明确的空列表标记；不能把未知页面当作空列表")
            if items and marked_empty:
                raise ValueError("记录与空列表标记同时存在；不能确认列表结构")
            if marked_empty:
                return ProcessResult(confirmed_empty=True)
        fields = extract.get("fields", {})
        # ★ 2026-11-27：内嵌 SSR 数据的记录集合（__NEXT_DATA__ / __NUXT__ …）。
        #   DOM 里没有列表容器，记录来自 <script> 里的 JSON。见 `embedded_json` 模块。
        embedded_spec = extract.get("embedded_json")
        embedded_items: list[Any] | None = None
        if isinstance(embedded_spec, dict):
            embedded_items = _embedded_items(embedded_spec, structured)
        # ★ 2026-11-27：把**文档级**字段从列表字段里摘出来，单独成一条记录。
        #
        #   不摘出来的后果（实测 thunderbit.com）：列表 30 行，每行的「定价」
        #   都拿到同一个 "Free" —— 那描述的是整页那**一个**产品，不是这一行。
        #   广播出去的每个值都是错的，而且从输出里完全看不出来。
        #
        #   ★ 只在**确实有列表容器**时才拆：单页单对象（无 item_selector）时
        #     「一行」就等于「整页」，拆开只会平白多出一条重复记录。
        doc_fields: dict[str, Any] = {}
        # ★ 2026-11-27：内嵌数据当数据源时，记录的「父容器」就是载荷里的记录集合本身。
        #   字段规则里的 path 是**相对那条记录**的 JSONPath（与 JSONProcessor 一致）。
        if embedded_items is not None:
            if not fields:
                # 没有字段规则 ⇒ 整条记录原样交付（与 JSON 模式 `fields: {}` 同义）。
                return ProcessResult(records=[
                    ExtractedRecord(
                        result.final_url,
                        "embedded_item",
                        item if isinstance(item, dict) else {"value": item},
                        {"item": index, "source": "embedded_json"},
                    )
                    for index, item in enumerate(embedded_items, 1)
                ])
            items = list(embedded_items)
            item_selector = ""
        if item_selector and isinstance(fields, dict):
            for _name, _rule in fields.items():
                if is_document_level_rule(_rule):
                    doc_fields[str(_name)] = _rule
        if doc_fields:
            fields = {k: v for k, v in fields.items() if str(k) not in doc_fields}
        keep_missing_required = bool(item_selector and fields and any(
            isinstance(rule, dict) and rule.get("required") is True for rule in fields.values()))
        # 默认行里的标题来自整页，不必为每条记录重新遍历整棵树。
        page_title = page_heading = ""
        if items and not fields:
            title_nodes = select_nodes(document, "title")
            heading_nodes = select_nodes(document, "h1")
            page_title = node_text(title_nodes[0]) if title_nodes else ""
            page_heading = node_text(heading_nodes[0]) if heading_nodes else ""
        truncations = 0
        records: list[ExtractedRecord] = []
        for index, item in enumerate(items, 1):
            data: dict[str, Any] = {}
            evidence: dict[str, Any] = {}
            if fields:
                for name, rule in fields.items():
                    # B-P2-1：单条规则 CSS/XPath 语法异常按字段隔离，失败字段记入 trace
                    # （错误类型 + 消息）并跳过，其余字段继续提取。
                    try:
                        if is_embedded_relative_rule(rule):
                            value, trace = _embedded_value(
                                item, rule, base_url=base_url
                            )
                        else:
                            handled, value, trace = _structured_rule(
                                str(name), rule, structured, base_url=base_url
                            )
                            if not handled:
                                value, trace = _apply_rule(item, rule, base_url=base_url)
                    except Exception as exc:  # noqa: BLE001 - 字段级隔离，禁止冒泡中断整页
                        LOGGER.warning("字段 %s 选择器/规则执行失败，已跳过: %s: %s",
                                       name, type(exc).__name__, exc)
                        evidence[str(name)] = {
                            "source_url": result.final_url,
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                            "confidence": 0.0,
                        }
                        continue
                    if value is not None:
                        data[str(name)] = value
                    evidence[str(name)] = {"source_url": result.final_url, **trace}
            else:
                body_text = node_text(item)
                if len(body_text) > HTML_FALLBACK_TEXT_LIMIT:
                    truncations += 1
                    body_text = body_text[:HTML_FALLBACK_TEXT_LIMIT]
                data = {
                    "url": result.final_url,
                    "title": page_title,
                    "heading": page_heading,
                    "text": body_text,
                }
                if structured["jsonld"]:
                    data["structured_data"] = structured["jsonld"]
                if structured["open_graph"]:
                    data["open_graph"] = structured["open_graph"]
                if structured["twitter"]:
                    data["twitter"] = structured["twitter"]
                if structured["browser_responses"]:
                    data["browser_api_responses"] = structured["browser_responses"]
            if data or keep_missing_required:
                records.append(ExtractedRecord(result.final_url, "html_item", data, {"item": index, **evidence}))
        # 文档级字段**只取一次**，单独一条记录。record_type 用 `document`，
        # 让下游能按粒度分流（`record_id` 已按 record_type 分键，不会相撞）。
        if doc_fields:
            doc_data: dict[str, Any] = {}
            doc_evidence: dict[str, Any] = {}
            for name, rule in doc_fields.items():
                try:
                    handled, value, trace = _structured_rule(
                        name, rule, structured, base_url=base_url
                    )
                except Exception as exc:  # noqa: BLE001 - 字段级隔离
                    LOGGER.warning("文档级字段 %s 执行失败，已跳过: %s: %s",
                                   name, type(exc).__name__, exc)
                    continue
                if not handled:
                    # 声明成文档级却给了纯选择器规则 ⇒ 不静默丢，按整页取一次
                    value, trace = _apply_rule(document, rule, base_url=base_url)
                if value is not None:
                    doc_data[name] = value
                doc_evidence[name] = {"source_url": result.final_url, **trace}
            if doc_data:
                records.append(
                    ExtractedRecord(result.final_url, "document", doc_data,
                                    {"item": 0, "grain": "document", **doc_evidence})
                )
        return ProcessResult(records=records, html_fallback_text_truncations=truncations)


#: 引号键 / 切片的分词逻辑在 `core/json_path_syntax.py`（与校验器共用一份，
#: 已在模块顶部以 `_split_path` 别名导入）：两套分词一旦只在一边支持新语法，
#: 就会回到「校验说行、运行说不行」。


def _json_path_using(value: Any, path: str, tokenize: Callable[[str], Sequence[Segment]]) -> list[Any]:
    if path in {'', '$', '.'}:
        return [value]
    # 分词同时完成「不支持语法 / 无法解析」判定（与在线校验器、配置校验同一份）。
    segments = tokenize(path)
    current = [value]
    for kind, payload in segments:
        next_values: list[Any] = []
        for item in current:
            if kind == 'star':
                if isinstance(item, list):
                    next_values.extend(item)
            elif kind == 'index':
                if isinstance(item, list):
                    position = int(payload)
                    if 0 <= position < len(item):
                        next_values.append(item[position])
                elif isinstance(item, dict) and payload in item:
                    # 数字段对 dict 按**原始数字串**当键命中（`$.00` 取键 `00`）。
                    next_values.append(item[payload])
            elif kind == 'slice':
                if isinstance(item, list):
                    next_values.extend(item[slice(*payload)])
            elif isinstance(item, dict) and payload in item:
                next_values.append(item[payload])
        current = next_values
    return current


def json_path(value: Any, path: str) -> list[Any]:
    return _json_path_using(value, path, _split_path)


_RESPONSE_PATH_ENTRIES = 64
_RESPONSE_PATH_CHARACTERS = 8192
_RESPONSE_PATH_MAX_LENGTH = 256


def _response_path_tokenizer() -> Callable[[str], Sequence[Segment]]:
    """Memoize only successful path syntax, for one response and within both caps."""
    tokens_by_path: dict[str, tuple[Segment, ...]] = {}
    retained = 0

    def tokenize(path: str) -> Sequence[Segment]:
        nonlocal retained
        previous = tokens_by_path.get(path)
        if previous is not None:
            return previous
        parsed = _split_path(path)
        if len(tokens_by_path) >= _RESPONSE_PATH_ENTRIES or len(path) > _RESPONSE_PATH_MAX_LENGTH:
            return parsed
        # Include the raw key and each retained token string; no response values enter this map.
        characters = len(path) + sum(len(payload) for _, payload in parsed if isinstance(payload, str))
        if characters > _RESPONSE_PATH_CHARACTERS - retained:
            return parsed
        immutable = tuple(parsed)
        tokens_by_path[path] = immutable
        retained += characters
        return immutable

    return tokenize


def _json_field_selection(
    item: Any, name: Any, rule: Any, *, resolve: Callable[[Any, str], list[Any]] | None = None,
) -> tuple[str, list[Any], bool]:
    """Select the first matching path; track a present, empty array for all:true."""
    get_values = json_path if resolve is None else resolve
    candidates = rule.get("paths") if isinstance(rule, dict) else None
    paths = (
        [str(value) for value in candidates]
        if isinstance(candidates, list) and candidates
        else [str(rule.get("path", name)) if isinstance(rule, dict) else str(rule)]
    )
    many = isinstance(rule, dict) and rule.get("all") is True
    empty_array_path = None
    nullable_match: tuple[str, list[Any], bool] | None = None
    for candidate in paths:
        values = get_values(item, candidate)
        if values:
            if many or values[0] is not None or len(paths) == 1:
                return candidate, values, True
            # For a scalar with declared aliases, prefer the first usable alias.
            # Remember an explicit null only if none of the alternatives has a value.
            if nullable_match is None:
                nullable_match = (candidate, values, True)
            continue
        if many and empty_array_path is None and candidate.endswith("[*]"):
            parents = get_values(item, candidate[:-3] or "$")
            if parents and all(isinstance(parent, list) and not parent for parent in parents):
                empty_array_path = candidate
    if nullable_match is not None:
        return nullable_match
    if empty_array_path is not None:
        return empty_array_path, [], True
    return paths[0], [], False


def json_field_values(item: Any, name: Any, rule: Any) -> tuple[str, list[Any]]:
    """Return the selected path and its matches (also used by config verification)."""
    path, values, _ = _json_field_selection(item, name, rule)
    return path, values


def _columnar_json_items(items: list[Any]) -> list[dict[str, Any]]:
    if len(items) != 1 or not isinstance(items[0], dict) or not items[0]:
        raise ValueError("列式 JSON 的 item_path 必须指向一个包含数组列的对象")
    columns = items[0]
    if any(not isinstance(values, list) for values in columns.values()):
        raise ValueError("列式 JSON 的每列必须是数组")
    if len({len(values) for values in columns.values()}) != 1:
        raise ValueError("列式 JSON 的数组长度不一致")
    return [dict(zip(columns, row, strict=True)) for row in zip(*columns.values(), strict=True)]


class JSONProcessor:
    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def process(self, result: FetchResult) -> ProcessResult:
        extract = self.config.section("extract")
        is_paper_metadata = "paper_metadata" in extract
        array_path = collection_reference(extract)
        literal = collection_root_literal(extract) if array_path is not None else None
        if is_paper_metadata:
            # Parse the JSON wire bytes: json.loads recognizes Unicode BOMs.
            payload = safe_json_loads(result.body)
        else:
            body = decode_body(result)
            payload = safe_json_loads(body) if literal is None else checked_collection_root(body, literal)
        if payload is None and not is_paper_metadata:
            # S2.5.14：错误带上 URL 上下文，便于定位具体响应
            raise ValueError(f"响应体不是合法 JSON，无法按 JSON 模式提取（{result.final_url}）")
        # An Action API error is authoritative even if the response also contains a
        # complete-looking query result. "error" can be ordinary data in generic JSON.
        if self.config.section("source").get("kind") == "site_mediawiki" and isinstance(payload, dict):
            error, errors = payload.get("error"), payload.get("errors")
            if (isinstance(error, dict) and error) or (isinstance(errors, list) and errors):
                # Do not copy server-controlled error text into logs or reports.
                raise ValueError("MediaWiki API 返回错误，不能当作零条记录或完整结果")
        resolve = partial(_json_path_using, tokenize=_response_path_tokenizer())
        paper_rows = None
        if is_paper_metadata:
            from ..core.paper_metadata import selected_papers

            paper_rows = selected_papers(payload, extract["paper_metadata"])
            items = []
        elif array_path is None:
            items = resolve(payload, str(extract.get("item_path", "$")))
        else:
            parents = resolve(payload, array_path)
            if len(parents) != 1 or not isinstance(parents[0], list) or not all(isinstance(item, dict) for item in parents[0]):
                error = CollectionContractMismatchError if literal is not None else ValueError
                raise error(f"声明的列表 {array_path} 不存在或不是一个对象数组；不能当作零条记录")
            items = parents[0]
            if not items:
                return ProcessResult(confirmed_empty=True)
        columnar = extract.get("json_columnar", False)
        if not isinstance(columnar, bool):
            raise ValueError("extract.json_columnar 须为布尔值")
        if columnar:
            items = _columnar_json_items(items)
        fields = extract.get("fields", {})
        records: list[ExtractedRecord] = []
        indexed_items = enumerate(items, 1) if paper_rows is None else paper_rows
        for index, item in indexed_items:
            if item is None:
                # Null elements are not rows with a field whose value is null.
                # They never certify a collection as empty.
                continue
            if fields:
                data: dict[str, Any] = {}
                evidence: dict[str, Any] = {}
                for name, rule in fields.items():
                    path, values, present = _json_field_selection(item, name, rule, resolve=resolve)
                    value: Any = values if isinstance(rule, dict) and rule.get("all") else (values[0] if values else None)
                    entry = {
                        "source_url": result.final_url,
                        "path": path,
                        "matches": len(values),
                        "raw_value": values[0] if values else None,
                        "clean_value": value,
                        "rule": dict(rule) if isinstance(rule, dict) else {"path": str(rule)},
                        "confidence": 1.0 if values else 0.0,
                    }
                    # 走查 R4.3：JSON 侧的"地址"信号是**路径叶子名** —— 键名是载荷给的，
                    # 不是从用户可见的字段名猜的（后者会把「链接文本」也当成地址）。
                    value, entry = _with_absolutized_value(
                        value,
                        entry,
                        kind=_address_rule_kind(rule, key_path=path),
                        base_url=result.final_url,
                    )
                    # Preserve a matched scalar null by default. Setting
                    # preserve_null:false restores omission of that scalar; it
                    # does not remove/null-shift elements of a selected array.
                    keep_null = not isinstance(rule, dict) or rule.get("preserve_null", True)
                    if present and (value is not None or keep_null):
                        data[str(name)] = value
                    evidence[str(name)] = entry
            else:
                data = item if isinstance(item, dict) else {"value": item}
                evidence = {"path": extract.get("item_path", "$")}
            records.append(ExtractedRecord(result.final_url, "json_item", data, {"item": index, **evidence}))
        return ProcessResult(records=records)


class TextProcessor:
    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def process(self, result: FetchResult) -> ProcessResult:
        return ProcessResult(records=[ExtractedRecord(
            result.final_url,
            "text",
            {"url": result.final_url, "content_type": result.content_type, "text": decode_body(result)[:200_000]},
        )])


#: 网格展开的列数上限 —— 防御病态 colspan（`colspan="100000"` 会把一行展开成
#: 十万列，占内存且下游无法消费）。超出即截断并记一条 shape 问题，而不是静默
#: 产出一条超宽行。
_MAX_TABLE_COLUMNS = 512

#: 表体分组标签（`thead` / `tbody` / `tfoot`）。
_ROW_GROUPS = frozenset({"thead", "tbody", "tfoot"})


def _tag_name(node: Any) -> str:
    """节点标签名（bs4 用 ``.name``，内置 mini 树用 ``.tag``）。"""
    name = getattr(node, "name", None)
    if isinstance(name, str):
        return name.lower()
    tag = getattr(node, "tag", None)
    return tag.lower() if isinstance(tag, str) else ""


def _parent(node: Any) -> Any:
    return getattr(node, "parent", None)


def _nearest_ancestor(node: Any, tag: str) -> Any:
    current = _parent(node)
    while current is not None:
        if _tag_name(current) == tag:
            return current
        current = _parent(current)
    return None


def _own_rows(table: Any) -> list[Any]:
    """本表**自己**的 ``tr``。

    ★ ``select_nodes(table, "tr")`` 是**后代**选择器 —— 嵌套表的行会被当外层表的行，
      外层行因此多出几列、内层行被重复导出。归属判据是「最近的 ``table`` 祖先就是
      本表」，而不是「是不是本表的后代」。
    """
    return [row for row in select_nodes(table, "tr") if _nearest_ancestor(row, "table") is table]


def _own_cells(row: Any) -> list[Any]:
    """本行**自己**的 ``th`` / ``td``（嵌套表的单元格不算本行的）。"""
    return [cell for cell in select_nodes(row, "th, td") if _nearest_ancestor(cell, "tr") is row]


def _row_group(row: Any) -> str:
    """行所在的分组：``thead`` / ``tbody`` / ``tfoot`` / ``""``（无分组）。"""
    current = _parent(row)
    while current is not None:
        tag = _tag_name(current)
        if tag == "table":
            return ""
        if tag in _ROW_GROUPS:
            return tag
        current = _parent(current)
    return ""


def _span_value(cell: Any, name: str, problems: list[dict[str, str]]) -> int:
    """读 ``colspan`` / ``rowspan``；非法值按 1 处理并**记一条问题**（不猜）。"""
    raw = node_attr(cell, name)
    if raw is None:
        return 1
    text = str(raw).strip()
    if not text:
        return 1
    try:
        value = int(text)
    except ValueError:
        problems.append({
            "check": "cells",
            "message": f"{name}={raw!r} 不是整数，按 1 处理 —— 源表格的 span 声明不可信",
        })
        return 1
    if value < 1:
        problems.append({
            "check": "cells",
            "message": (
                f"{name}={value} 不是正整数，按 1 处理"
                "（HTML 里 colspan=0 的语义是「到列组末尾」，无法确定）"
            ),
        })
        return 1
    return value


def _expand_grid(rows: list[Any], problems: list[dict[str, str]]) -> list[dict[int, dict[str, Any]]]:
    """把 colspan/rowspan 展开成**列对齐**的二维网格。

    ★ 只做列对齐，**不做语义还原**：被 colspan/rowspan 覆盖的位置 ``own=False``，
      数据里留空 —— 「这一格该填什么」是语义判断，猜错比留空更糟。

    每个位置的值是 ``{"cell", "colspan", "rowspan", "row", "column", "own", "covered_by"}``：
    ``own=True`` 表示该位置有独立的源单元格；``False`` 表示被本行 colspan 或上方
    rowspan 覆盖（``covered_by`` 记是哪一种）。

    ★ ``gap``（本行某列既没有源单元格也没有被覆盖）不会被抹平 —— 它是「源表格结构
      不完整」的信号，由判据报出来。
    """
    spans: dict[int, dict[int, dict[str, Any]]] = {}
    slots: list[dict[int, dict[str, Any]]] = []
    #: 已因列数上限截断而报过问题的行（同一行只报一条，不按单元格重复）。
    truncated_rows: set[int] = set()
    for row_index, row in enumerate(rows):
        line: dict[int, dict[str, Any]] = dict(spans.pop(row_index, {}))
        column = 0
        for cell in _own_cells(row):
            while column in line:  # 该列已被上方 rowspan 占用
                column += 1
            colspan = _span_value(cell, "colspan", problems)
            rowspan = _span_value(cell, "rowspan", problems)
            if column + colspan > _MAX_TABLE_COLUMNS:
                colspan = max(1, _MAX_TABLE_COLUMNS - column)
                if row_index not in truncated_rows:
                    truncated_rows.add(row_index)
                    problems.append({
                        "check": "shape",
                        "message": (
                            f"第 {row_index + 1} 行的 colspan 超出 {_MAX_TABLE_COLUMNS} 列上限，已截断"
                            " —— 该行结构不完整，列对齐不可信"
                        ),
                    })
            rowspan = min(rowspan, len(rows) - row_index)
            entry: dict[str, Any] = {
                "cell": cell, "colspan": colspan, "rowspan": rowspan,
                "row": row_index, "column": column, "own": True, "covered_by": "",
            }
            line[column] = entry
            for offset in range(1, colspan):
                line[column + offset] = {**entry, "own": False, "covered_by": "colspan"}
            for down in range(1, rowspan):
                target = spans.setdefault(row_index + down, {})
                for offset in range(colspan):
                    target[column + offset] = {**entry, "own": False, "covered_by": "rowspan"}
            column += colspan
        slots.append(line)
    return slots


def _line_width(line: dict[int, dict[str, Any]]) -> int:
    return max(line) + 1 if line else 0


def _is_header_row(row: Any) -> bool:
    """这一行是不是**列头行**。

    ★ ``tbody`` / ``tfoot`` 里的 ``th`` 是**行内表头**（那一行的标题），不是列头。
      旧判据只看「有没有 th」，于是 ``<tbody><tr><th>行标题</th><td>1</td></tr>``
      会被当成第二个表头行 —— 整张表因此一个数据行都没有。
    """
    group = _row_group(row)
    if group == "thead":
        return True
    if group in {"tbody", "tfoot"}:
        return False
    return any(_tag_name(cell) == "th" for cell in _own_cells(row))


def _header_run(rows: list[Any]) -> list[int]:
    """**开头连续**的表头行下标（遇到第一个非表头行即停）。"""
    run: list[int] = []
    for index, row in enumerate(rows):
        if not _is_header_row(row):
            break
        run.append(index)
    return run


def _summarize_names(names: list[str], limit: int = 5) -> str:
    """把一串列名压成一句可读文案（超出 limit 用「等 N 列」收尾）。"""
    listed = "、".join(names[:limit])
    return f"{listed} 等 {len(names)} 列" if len(names) > limit else listed


def _column_names(
    header_line: dict[int, dict[str, Any]] | None,
    width: int,
    problems: list[dict[str, str]],
) -> list[str]:
    """列名：来自表头行；缺失/为空/重复时按位置补齐并**记问题**。

    ★ 同类问题**按类聚合**成一条，而不是每列一条：一个 `colspan="9999"` 的行
      会展开出几百列，逐列报会让 `problems` 变成几百条无法阅读的文案。
    """
    names: list[str] = []
    missing: list[str] = []
    covered: list[str] = []
    blank: list[str] = []
    if header_line:
        for column in range(width):
            entry = header_line.get(column)
            if entry is None:
                names.append(f"column_{column + 1}")
                missing.append(names[-1])
                continue
            if not entry["own"]:
                origin = header_line.get(entry["column"], entry)
                text = node_text(origin["cell"]).strip()
                names.append(f"{text or f'column_{column + 1}'} __{column + 1}")
                covered.append(names[-1])
                continue
            text = node_text(entry["cell"]).strip()
            if not text:
                names.append(f"column_{column + 1}")
                blank.append(names[-1])
                continue
            names.append(text)
    else:
        names = [f"column_{column + 1}" for column in range(width)]
    if missing:
        problems.append({
            "check": "header",
            "message": (
                f"表头有 {len(missing)} 列没有单元格，列名按位置推断"
                f"（{_summarize_names(missing)}）"
            ),
        })
    if covered:
        problems.append({
            "check": "header",
            "message": (
                f"表头有 {len(covered)} 列被跨列表头覆盖，列名按位置补齐"
                f"（{_summarize_names(covered)}）—— 多级表头的列语义无法确定"
            ),
        })
    if blank:
        problems.append({
            "check": "header",
            "message": f"表头有 {len(blank)} 列为空，列名按位置推断（{_summarize_names(blank)}）",
        })

    unique: list[str] = []
    seen: dict[str, int] = {}
    renamed: list[str] = []
    for name in names:
        count = seen.get(name, 0) + 1
        seen[name] = count
        if count == 1:
            unique.append(name)
            continue
        unique.append(f"{name}_{count}")
        renamed.append(f"{name!r}→{unique[-1]!r}")
    if renamed:
        problems.append({
            "check": "header",
            "message": (
                f"表头名有 {len(renamed)} 处重复，已加序号区分"
                f"（{_summarize_names(renamed)}）—— 源表格列名不唯一，改名只为不丢数据"
            ),
        })
    return unique


class TableProcessor:
    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def process(self, result: FetchResult) -> ProcessResult:
        # Table expansion uses a separate Python grid and does not mutate the DOM.
        document = parse_html_shared(decode_body(result))
        selector = str(self.config.section("extract").get("table_selector", "table"))
        # S2.5.32：extract.fields 参与列选择/过滤，不再被忽略
        raw_fields = self.config.section("extract").get("fields", {})
        fields: dict[str, Any] = raw_fields if isinstance(raw_fields, dict) else {}
        records: list[ExtractedRecord] = []
        for table_index, table in enumerate(select_nodes(document, selector), 1):
            rows = _own_rows(table)
            if not rows:
                continue
            problems: list[dict[str, str]] = []
            slots = _expand_grid(rows, problems)
            header_run = _header_run(rows)
            header_detected = bool(header_run)
            # ★ 多行表头由判据侧按 header_rows 判定（table_fidelity._check_header）——
            #   同一事实只报一次，两处各写一套文案会让用户读到两条近义的话。
            header_line = slots[header_run[0]] if header_run else None
            width = max((_line_width(line) for line in slots), default=0)
            names = _column_names(header_line, width, problems)
            reference_width = _line_width(header_line) if header_line else width

            data_indices = [index for index in range(len(rows)) if index not in set(header_run)]
            row_headers = [
                index for index in data_indices
                if any(_tag_name(cell) == "th" for cell in _own_cells(rows[index]))
            ]
            if row_headers:
                problems.append({
                    "check": "header",
                    "message": (
                        f"有 {len(row_headers)} 个数据行含 th（行内表头）"
                        " —— 行表头的语义无法自动判定，这些行已按数据行导出"
                    ),
                })
            footers = [index for index in data_indices if _row_group(rows[index]) == "tfoot"]
            if footers:
                problems.append({
                    "check": "shape",
                    "message": (
                        f"有 {len(footers)} 行位于 tfoot（汇总区），已按数据行导出"
                        " —— 汇总行与明细行混在一起，是否该导出需人工确认"
                    ),
                })

            table_records: list[ExtractedRecord] = []
            for row_index, source_index in enumerate(data_indices, 1):
                row = rows[source_index]
                line = slots[source_index]
                row_width = _line_width(line)
                values: list[str] = []
                spanned: list[dict[str, Any]] = []
                covered: list[str] = []
                empty: list[str] = []
                for column in range(row_width):
                    key = names[column] if column < len(names) else f"column_{column + 1}"
                    entry = line.get(column)
                    # ★ ``entry is None`` 在本算法下不可能发生（单元格按列连续放置，
                    #   遇到被 rowspan 占用的列就右移），所以这里不做「列空洞」分支 ——
                    #   写一个永不触发的判据会被读成「已验证无空洞」。
                    #   「本行列数少于参照列数」由 shape 判据负责。
                    #   ``assert`` 在这里是把「不可能」钉成**可执行事实**：
                    #   将来若改了展开算法导致真出现空洞，测试会立刻炸，而不是
                    #   静默跳过这一列（那会让整行少一列而无人发现）。
                    assert entry is not None, f"网格展开出现列空洞：第 {row_index} 行第 {column} 列"
                    if not entry["own"]:
                        covered.append(key)
                        values.append("")
                        continue
                    text = node_text(entry["cell"]).strip()
                    values.append(text)
                    if not text:
                        empty.append(key)
                    if entry["colspan"] > 1 or entry["rowspan"] > 1:
                        spanned.append({
                            "column": key,
                            "colspan": entry["colspan"],
                            "rowspan": entry["rowspan"],
                        })
                    if select_nodes(entry["cell"], "table"):
                        problems.append({
                            "check": "cells",
                            "message": (
                                f"第 {row_index} 行的 {key} 单元格内含嵌套表格，"
                                "其文本已并入本单元格 —— 嵌套结构无法自动拆解"
                            ),
                        })
                if not row_width:
                    continue  # 源表格里的空行：记进 data_rows，由 shape 判据报出
                if fields:
                    data = _extract_table_fields(row, names, fields, values)
                    if not data:
                        continue
                else:
                    data = {
                        (names[column] if column < len(names) else f"column_{column + 1}"): values[column]
                        for column in range(row_width)
                    }
                table_records.append(ExtractedRecord(
                    result.final_url, "html_table_row", data,
                    {
                        "table": table_index,
                        "row": row_index,
                        "selector": selector,
                        "_table_structure": {
                            "table": table_index,
                            "row": row_index,
                            "selector": selector,
                            "columns": names,
                            "header_columns": reference_width,
                            "header_detected": header_detected,
                            "header_rows": len(header_run),
                            "row_columns": row_width,
                            "spanned_cells": spanned,
                            "covered_columns": covered,
                            "empty_columns": empty,
                            # 本行按**源列名**的网格值（不是 record.data ——
                            # 配了 extract.fields 时 data 的键被改名，判据读不到列）。
                            "_grid_values": dict(zip(names[:row_width], values, strict=False)),
                        },
                    },
                ))

            # 表级事实要等全部行处理完才知道（行数、哪些列是数值列）。
            # ★ 用**实际产出**的记录数而不是源行数 —— 配了 extract.fields 时行会被
            #   过滤掉，那正是「行数与源不一致」，必须让判据看得见。
            from ..quality.table_fidelity import is_numeric_column

            numeric_columns = [
                name for name in names
                if is_numeric_column([
                    record.evidence["_table_structure"]["_grid_values"].get(name)
                    for record in table_records
                ])
            ]
            for record in table_records:
                structure = record.evidence["_table_structure"]
                structure["table_columns"] = width
                structure["data_rows"] = len(data_indices)
                structure["emitted_rows"] = len(table_records)
                structure["numeric_columns"] = numeric_columns
                structure["numeric_values"] = {
                    name: structure["_grid_values"].get(name) for name in numeric_columns
                }
                del structure["_grid_values"]
                structure["structure_problems"] = list(problems)
            records.extend(table_records)
        return ProcessResult(records=records)


def _extract_table_fields(
    row: Any,
    headers: list[str],
    fields: dict[str, Any],
    values: list[str] | None = None,
) -> dict[str, Any]:
    """S2.5.32：按 extract.fields 规则从表格行提取字段。

    规则支持：``{"column": "表头名" | int 索引}`` 或 ``{"selector": "td.x"}``；
    字符串简写视为表头名。

    ★ ``column`` 现在索引**展开后的网格**（``values``）而不是「本行第 N 个源单元格」：
      源行有 colspan 时两者会差开，旧行为等于让用户配的列号指向错误的列。
    """
    data: dict[str, Any] = {}
    for name, rule in fields.items():
        # B-P2-1：表格字段规则异常按字段隔离，坏选择器不中断整行提取。
        try:
            column = rule if isinstance(rule, str) else (rule or {}).get("column")
            value: str | None = None
            if column is None:
                selector = (rule or {}).get("selector")
                if isinstance(selector, str) and selector:
                    target = select_nodes(row, selector)
                    value = " ".join(node_text(cell).strip() for cell in target).strip() if target else None
            elif isinstance(column, int):
                if values is not None:
                    value = values[column] if 0 <= column < len(values) else None
                else:
                    cells = _own_cells(row)
                    value = node_text(cells[column]).strip() if 0 <= column < len(cells) else None
            else:
                wanted = str(column).strip().casefold()
                index = next(
                    (i for i, header in enumerate(headers) if str(header).strip().casefold() == wanted),
                    None,
                )
                if index is None:
                    value = None
                elif values is not None:
                    value = values[index] if index < len(values) else None
                else:
                    cells = _own_cells(row)
                    value = node_text(cells[index]).strip() if index < len(cells) else None
            if value:
                data[str(name)] = value
        except Exception as exc:  # noqa: BLE001 - 字段级隔离
            LOGGER.warning("表格字段 %s 提取失败，已跳过: %s: %s", name, type(exc).__name__, exc)
            continue
    return data


def choose_processor(result: FetchResult) -> str:
    content_type = result.content_type
    prefix = result.body[:256].lstrip().lower()
    if "json" in content_type or result.final_url.lower().endswith(".json"):
        return "json"
    if prefix.startswith((b"{", b"[")):
        return "json"
    if "html" in content_type or result.final_url.lower().endswith((".html", ".htm", "/")):
        return "html"
    if prefix.startswith((b"<!doctype html", b"<html")):
        return "html"
    if content_type.startswith("text/") or "xml" in content_type:
        return "text"
    return "binary"


def register(registry) -> None:
    from .article_component import ArticleComponentExtractor
    from .oai_pmh import OaiPmhProcessor

    registry.register_extractor("component-article", partial(ArticleComponentExtractor, decode_body=decode_body))
    registry.register_processor("html", HTMLProcessor)
    registry.register_processor("json", JSONProcessor)
    registry.register_processor("oai-pmh", OaiPmhProcessor)
    registry.register_processor("text", TextProcessor)
    registry.register_processor("table", TableProcessor)
