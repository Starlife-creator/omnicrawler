"""智能爬虫 — 自动分析网页 DOM 结构，推断列表/详情/分页模式，生成字段配置。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from omnicrawler.core.utils import user_agent
from omnicrawler.extraction.embedded_json import (
    describe_choice as describe_choice,
)
from omnicrawler.extraction.embedded_json import (
    find_embedded_records as find_embedded_records,
)
from omnicrawler.extraction.item_path import (
    ItemPathCandidate as ItemPathCandidate,
)
from omnicrawler.extraction.item_path import (
    _segment as _segment,
)
from omnicrawler.extraction.item_path import (
    is_close_call as is_close_call,
)
from omnicrawler.extraction.item_path import (
    is_representable as is_representable,
)
from omnicrawler.extraction.item_path import (
    rank_item_paths as rank_item_paths,
)
from omnicrawler.extraction.item_path import (
    unrepresentable_path_keys as unrepresentable_path_keys,
)

from .dom_features import (
    _CSS_IDENT as _CSS_IDENT,
)
from .dom_features import (
    DOMNode as DOMNode,
)
from .dom_features import (
    _build_css as _build_css,
)
from .dom_features import (
    _parse_dom as _parse_dom,
)
from .dom_features import (
    _parse_dom_lxml as _parse_dom_lxml,
)
from .dom_features import (
    _parse_dom_selectolax as _parse_dom_selectolax,
)
from .dom_features import (
    _tag_name as _tag_name,
)
from .dom_features import (
    _walk as _walk,
)
from .field_inference import (
    _FIELD_CANDIDATES as _FIELD_CANDIDATES,
)
from .field_inference import (
    _FIELD_RULES as _FIELD_RULES,
)
from .field_inference import (
    _INTERACTION_SIGNALS as _INTERACTION_SIGNALS,
)
from .field_inference import (
    _ITEMPROP_NAMES as _ITEMPROP_NAMES,
)
from .field_inference import (
    _MAX_SINGLE_PAGE_FIELDS as _MAX_SINGLE_PAGE_FIELDS,
)
from .field_inference import (
    _SCRIPT_RE as _SCRIPT_RE,
)
from .field_inference import (
    _SCROLL_MARKUP_RE as _SCROLL_MARKUP_RE,
)
from .field_inference import (
    _SCROLL_ROUNDS as _SCROLL_ROUNDS,
)
from .field_inference import (
    _SCROLL_WIRING_RE as _SCROLL_WIRING_RE,
)
from .field_inference import (
    _WORD_NUMBERS as _WORD_NUMBERS,
)
from .field_inference import (
    _ancestor_class_context as _ancestor_class_context,
)
from .field_inference import (
    _class_value_node as _class_value_node,
)
from .field_inference import (
    _class_value_token as _class_value_token,
)
from .field_inference import (
    _classify_field as _classify_field,
)
from .field_inference import (
    _css_token as _css_token,
)
from .field_inference import (
    _explain_no_config as _explain_no_config,
)
from .field_inference import (
    _field_key as _field_key,
)
from .field_inference import (
    _fields_for_pattern as _fields_for_pattern,
)
from .field_inference import (
    _has_semantic_signal as _has_semantic_signal,
)
from .field_inference import (
    _infer_item_fields as _infer_item_fields,
)
from .field_inference import (
    _infer_leaf_item_fields as _infer_leaf_item_fields,
)
from .field_inference import (
    _infer_single_page_fields as _infer_single_page_fields,
)
from .field_inference import (
    _interaction_advice as _interaction_advice,
)
from .field_inference import (
    _interaction_failure_hint as _interaction_failure_hint,
)
from .field_inference import (
    _interaction_signals as _interaction_signals,
)
from .field_inference import (
    _is_value_class_part as _is_value_class_part,
)
from .field_inference import (
    _itemprop_field_name as _itemprop_field_name,
)
from .field_inference import (
    _observed_value_map as _observed_value_map,
)
from .field_inference import (
    _parent_css as _parent_css,
)
from .field_inference import (
    _product_detail_fields as _product_detail_fields,
)
from .field_inference import (
    _rel_selector as _rel_selector,
)
from .field_inference import (
    _relative_segments as _relative_segments,
)
from .field_inference import (
    _strip_value_classes as _strip_value_classes,
)
from .field_inference import (
    _unique_field_name as _unique_field_name,
)
from .field_inference import (
    _unique_relative_selector as _unique_relative_selector,
)
from .field_inference import (
    _usable_field_count as _usable_field_count,
)
from .field_inference import (
    infer_fields as infer_fields,
)
from .field_inference import (
    suggest_closest_field as suggest_closest_field,
)
from .pagination import (
    _PAGINATION_PARAMS as _PAGINATION_PARAMS,
)
from .pagination import (
    _iframe_locators as _iframe_locators,
)
from .pagination import (
    _max_page_number as _max_page_number,
)
from .pagination import (
    _page_parameter_in as _page_parameter_in,
)
from .pagination import (
    _pagination_config as _pagination_config,
)
from .pagination import (
    detect_pagination as detect_pagination,
)
from .pattern_detector import (
    _CHROME_TOKENS as _CHROME_TOKENS,
)
from .pattern_detector import (
    _HEADING_TAGS as _HEADING_TAGS,
)
from .pattern_detector import (
    _MIN_LIST_ITEMS as _MIN_LIST_ITEMS,
)
from .pattern_detector import (
    _VALUE_CHAR_RE as _VALUE_CHAR_RE,
)
from .pattern_detector import (
    RepeatingPattern as RepeatingPattern,
)
from .pattern_detector import (
    _distinct_child_tags as _distinct_child_tags,
)
from .pattern_detector import (
    _has_value_char as _has_value_char,
)
from .pattern_detector import (
    _is_assembled_container as _is_assembled_container,
)
from .pattern_detector import (
    _is_chrome_path as _is_chrome_path,
)
from .pattern_detector import (
    _is_heading_key as _is_heading_key,
)
from .pattern_detector import (
    _items_by_signature as _items_by_signature,
)
from .pattern_detector import (
    _node_signature as _node_signature,
)
from .pattern_detector import (
    _path_contains as _path_contains,
)
from .pattern_detector import (
    _squash_ws as _squash_ws,
)
from .pattern_detector import (
    _suppress_nested as _suppress_nested,
)
from .pattern_detector import (
    detect_repeating_patterns as detect_repeating_patterns,
)
from .result_quality import (
    meaningful_field_names as _meaningful_field_names,
)
from .result_quality import (
    quality_rank as _result_quality_rank,
)
from .result_quality import (
    verdict as _result_verdict,
)

#: 判「这其实是个详情页」时，列表项数上限。真正的列表页通常远多于这个数。
_DETAIL_PAGE_MAX_ITEMS = 6

#: 判「这其实是个详情页」时，允许的**业务字段**个数上限。
#: 详情页被误当列表时，填上的往往只有「链接文本 / 链接地址」这类导航字段。
_DETAIL_PAGE_MAX_FILLED_FIELDS = 1

#: 这些字段名说明「抓到的是导航/链接」，不是业务数据。
#: 与 `result_quality.FALLBACK_PREFIX`（`内容_<tag>`）互补：
#: 一个说「没认出语义」，一个说「认出来了但那是导航」。
_NAVIGATION_FIELD_NAMES = frozenset({"链接文本", "链接地址", "图片地址", "标题_1"})

#: 判「这其实是个详情页」时，框架**之外**至少要有的正文字符数。
#: 低于它说明整页几乎只有导航/侧边栏 —— 那是「页面没内容」，不是「详情页被误当列表」。
_DETAIL_PAGE_MIN_BODY_TEXT = 500

# ── 主入口 ─────────────────────────────────────────────────────────────

@dataclass
class IntelligentAnalysis:
    """智能分析结果。"""
    url: str
    patterns: list[RepeatingPattern] = field(default_factory=list)
    fields: list[dict[str, Any]] = field(default_factory=list)
    pagination: dict[str, Any] | None = None
    page_type: str = "unknown"      # list / detail / single / gallery / search
    confidence: float = 0.0


def analyze_page(html: str, url: str = "") -> IntelligentAnalysis:
    """分析页面结构，一次调用完成全部推断。

    Args:
        html: 页面 HTML 内容。
        url: 页面 URL（用于分页检测）。

    Returns:
        IntelligentAnalysis 包含模式、字段、分页信息。
    """
    nodes = _parse_dom(html)
    patterns = detect_repeating_patterns(nodes)
    fields = infer_fields(patterns, nodes, url)
    pagination = detect_pagination(html, url)

    # 判定页面类型
    if any(field.get("record_grain") == "detail" for field in fields):
        page_type = "detail"
        confidence = 0.9
    elif patterns and patterns[0].count >= 3 and not _is_chrome_path(patterns[0].css_path):
        # ★ 2026-11-27 修：**最像列表的那组落在页面框架里 ⇒ 这不是列表页**。
        #
        #   事故实测：`web-scraping.dev/reviews`（数据靠 graphql 异步取）的静态 HTML
        #   只有导航菜单与页脚链接在重复，`patterns[0]` 是 `nav.navbar`（count=5）。
        #   旧判据只看 `count >= 3` ⇒ `page_type = "list"`（confidence 0.57）。
        #
        #   后果有两层：
        #     ① 调用方（`site_inspector._structural_page_type`）据此推荐
        #        `generic/list-detail` —— 而那个页面根本没有业务列表；
        #     ② confidence 0.57 已经在说"我不确定"，但 page_type 仍给了确定答案。
        #
        #   判据与 `_check_verified` 里那条「容器落在页面框架 ⇒ 不是业务列表」同源，
        #   只是这里用于**分类**而不是拒绝。
        page_type = "list"
        confidence = min(0.95, 0.5 + patterns[0].score * 0.5)
    elif fields and len(fields) > 5:
        page_type = "detail"
        confidence = 0.7
    elif len(nodes) < 50:
        page_type = "single"
        confidence = 0.5
    else:
        page_type = "unknown"
        confidence = 0.3

    return IntelligentAnalysis(
        url=url, patterns=patterns, fields=fields,
        pagination=pagination, page_type=page_type, confidence=confidence,
    )


# ── JSON / API 载荷识别 ────────────────────────────────────────────────

_JSON_FIELD_NAMES: dict[str, str] = {
    "name": "名称", "title": "标题", "headline": "标题",
    "price": "价格", "amount": "金额", "cost": "金额",
    "author": "作者", "brand": "品牌", "category": "分类",
    "description": "描述", "desc": "描述", "body": "正文", "content": "正文",
    "email": "邮箱", "phone": "电话", "telephone": "电话", "mobile": "手机",
    "id": "编号", "sku": "编号", "code": "编号",
    "stock": "库存", "quantity": "库存", "inventory": "库存", "availability": "库存状态",
    "url": "链接地址", "link": "链接地址", "image": "图片地址", "thumbnail": "图片地址",
    "date": "日期", "created_at": "创建日期", "updated_at": "更新日期", "published_at": "发布日期",
    "rating": "评分", "score": "评分", "tags": "标签", "city": "城市", "country": "国家",
    "address": "地址", "latitude": "纬度", "longitude": "经度",
}


def _maybe_json_payload(text: str) -> Any | None:
    """若整段响应体是可解析的 JSON，返回解析结果，否则 None。"""
    stripped = text.lstrip()
    if not stripped or stripped[0] not in "[{":
        return None
    if len(stripped) > 8_000_000:
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


#: 单条 JSON 记录铺开后最多几列。★ 旧实现是 `list(sample.items())[:12]` ——
#: 按**字典插入序**砍掉第 13 个键之后的字段，静默缺列（走查 R4.2 一并修掉）。
#: 上限本身是为了挡住"记录有 60 个键 ⇒ 60 列宽表"，被省略的列必须**报出来**。
_JSON_FIELDS_CAP = 32

#: 嵌套**对象**最多铺平到第几层：`company.name`、`company.address.city`。
_JSON_NESTING_CAP = 2


def _json_fields(sample: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """把一条样本记录铺成字段表；返回 ``(fields, notes)``。

    走查 R4.2：旧实现 `if isinstance(value, (dict, list)): continue` 把 ``company`` /
    ``address`` 这类**嵌套对象整列丢掉**，用户拿到的是一张缺列的表。现在：

    - **嵌套对象**铺平成 ``parent.child``（至多 ``_JSON_NESTING_CAP`` 层）；
    - **标量数组**保留整列（值就是这个列表）；
    - **对象数组**不铺成列（会撑爆列数）—— 但**列进提醒**，不静默丢。
    """
    fields: dict[str, Any] = {}
    notes: list[str] = []
    nested_arrays: list[str] = []
    too_deep: list[str] = []
    omitted: list[str] = []

    def label_for(path: str, key: str) -> str:
        """优先用叶子键的中文标签；重名则退回完整路径（保证列名唯一）。

        ★ 2026-12-12：叶子键名改为**显式传入**，不再从路径字符串里 `rsplit(".")`
        反推 —— 引号键（`['a.b']`）里有点，反推会切出半个键名。
        """
        label = _JSON_FIELD_NAMES.get(key.casefold(), key)
        if label not in fields:
            return label
        candidate, index = path, 2
        while candidate in fields:
            candidate = f"{path}_{index}"
            index += 1
        return candidate

    def add_column(path: str, value: Any, key: str) -> None:
        if len(fields) >= _JSON_FIELDS_CAP:
            omitted.append(path)
            return
        fields[label_for(path, key)] = {"path": path}

    def visit(path: str, value: Any, depth: int, key: str) -> None:
        if isinstance(value, dict):
            if depth >= _JSON_NESTING_CAP:
                too_deep.append(path)
                return
            for child_key, child in value.items():
                # ★ 2026-12-12：键名含点 / 方括号时必须走引号键。此前这里按
                #   `f"{path}.{key}"` 拼，含点键会生成**取不到值**的列，而
                #   `unrepresentable_path_keys()` 已不再提醒 ⇒ 静默空列。
                segment = _segment(str(child_key))
                if segment is None:
                    continue  # 空键名无法表达成 JSONPath ⇒ 由 _json_configs 统一提醒
                visit(f"{path}{segment}", child, depth + 1, str(child_key))
            return
        if isinstance(value, list):
            if value and all(isinstance(item, dict) for item in value[:5]):
                nested_arrays.append(path)
                return
            add_column(path, value, key)
            return
        add_column(path, value, key)

    for key, value in sample.items():
        segment = _segment(str(key))
        if segment is None:
            continue
        # 顶层沿用既有的裸 key 写法（`id` 而不是 `.id`）；引号键原样保留。
        root = segment[1:] if segment.startswith(".") else segment
        visit(root, value, 0, str(key))

    if nested_arrays:
        notes.append(
            "以下嵌套数组未铺成列（记录内的对象数组会撑爆列数）："
            + "、".join(nested_arrays[:5])
            + "；如需取其中某个子字段，可手工加一个 extract.fields 项、path 写 "
            + f"{nested_arrays[0]}[*].<子字段>（多个匹配取首个，加 all: true 取全部）"
        )
    if too_deep:
        notes.append(
            f"以下嵌套超过 {_JSON_NESTING_CAP} 层未展开：" + "、".join(too_deep[:5])
        )
    if omitted:
        notes.append(
            f"字段数超过 {_JSON_FIELDS_CAP}，以下列已省略：" + "、".join(omitted[:5])
        )
    return fields, notes


def _item_path_advice(
    ranked: tuple[ItemPathCandidate, ...], chosen: ItemPathCandidate
) -> list[str]:
    """记录路径"拿不太准"时把候选说出来（走查 R4.2）。

    ★ 只在**非显而易见**时发言：选了单对象（``$``）、或最高分与次高分接近
    （`is_close_call`）。否则每条 JSON 分析都刷一行提醒，提醒就会被当噪声忽略
    —— 这是 R4.1 已经定过的调子。
    """
    if chosen.path != "$" and not is_close_call(ranked):
        return []
    listing = "；".join(
        f"{item.path}（{item.score} 分：{'、'.join(item.reasons)}）" for item in ranked[:3]
    )
    head = (
        "该 JSON 响应按「单对象」处理（item_path = $，整份响应即一条记录）"
        if chosen.path == "$"
        else f"记录路径有多个接近的候选，已取最高分 {chosen.path}"
    )
    return [f"{head}；可用 --item-path 改选。候选：{listing}"]


def _json_configs(
    payload: Any,
    url: str,
    project_name: str,
    *,
    advisories: list[str] | None = None,
    item_path_override: str = "",
) -> dict[str, Any] | None:
    """把 JSON API 响应转成 ``source.kind: rest`` + ``extract.mode: json`` 配置。

    实测背景（2026-09-12 场景测试）：对 ``jsonplaceholder.typicode.com/users``
    这类纯 API 地址，旧实现只走 HTML 分析路径——响应体是 JSON、DOM 里没有列表，
    于是生成 ``fields: {}`` 的空配置并"成功"退出，用户拿到 0 条记录。
    而 JSON 抽取链路本身完备（同一地址手工配 ``mode: json`` 可稳定取到
    10/10 条、字段完整度 1.0）——缺的只是**路由**。

    走查 R4.2 起，记录路径改**候选打分**（判据在 ``extraction/item_path.py``，
    与 ``api_discovery`` 共用一处），不再"第一个对象数组"；``item_path_override``
    是用户显式指定的路径（``auto-analyze --item-path``），优先于打分。
    """
    from omnicrawler.extraction.extractors import json_path

    ranked = rank_item_paths(payload, url=url)
    chosen: ItemPathCandidate | None = None

    if item_path_override:
        chosen_path = item_path_override
        values = json_path(payload, chosen_path)
        if not values:
            raise AutoConfigUnverifiedError(
                f"--item-path 在这份响应里取不到任何记录：{chosen_path}"
                "\n  可供选择的候选：" + ("；".join(item.path for item in ranked[:3]) or "（无）")
            )
        sample = values[0]
    else:
        if not ranked:
            return None
        chosen = ranked[0]
        chosen_path, sample = chosen.path, chosen.sample

    fields, notes = _json_fields(sample) if isinstance(sample, dict) else ({}, [])
    if not fields and isinstance(sample, dict):
        return None

    if advisories is not None:
        if chosen is not None:
            advisories.extend(_item_path_advice(ranked, chosen))
        unrepresentable = unrepresentable_path_keys(sample)
        if unrepresentable:
            advisories.append(
                "样本里这些键名为空，无法用 JSONPath 表达，已跳过："
                + "、".join(unrepresentable[:5])
            )
        advisories.extend(notes)

    return {
        "project": {"name": project_name},
        "source": {"kind": "rest", "seeds": [url]},
        "crawl": {"max_pages": 1, "same_host": True},
        "http": {"user_agent": user_agent("+bot"), "respect_robots": True},
        "extract": {"mode": "json", "item_path": chosen_path, "fields": fields},
        "outputs": {"jsonl": True, "csv": True, "xlsx": True},
    }


# ── 自我验证：把"猜出来的配置"拿真实抽取器跑一遍 ────────────────────────

#: 把 `analyze_to_config` 已经做过的验证结果留给调用方复用。
#:
#: 键是 `(html 哈希, 配置签名)`，值是验证报告。**不再用 `id(config)`**。
#:
#: ★ 2026-11-28：`id(config)` 做键有两个问题，其中一个是**真的偶发失败**。
#:
#:   1. `id()` 在对象被回收后会被下一个 dict 复用。此前靠「再比一次 html 哈希」
#:      兜底，但当两份 HTML **恰好相同**时兜不住 —— 于是返回上一份配置的报告。
#:      实测表现：`test_report_is_not_reused_for_a_new_config_object` 偶发失败
#:      （单跑必过、整目录跑偶尔红），正是这个机制。
#:   2. 语义上也不对：验证结果只取决于 `extract` 段与 HTML（`verify_config` 只读
#:      这两个），**与配置对象是哪一个实例无关**。两个内容相同的配置理应命中。
#:
#: ★ 仍然必须带配置签名（2026-11-27 实测到的真缺陷）：`apply_task_goal` 会**原地改**
#:   `config["extract"]["fields"]`（按用户需求收窄）。配置对象身份没变、HTML 也没变，
#:   但验证结果早就过期了 —— 复用它会让 `--request` 后的自检报告显示**旧的字段集**
#:   （实测：需求要 2 个字段，报告仍说 4 个）。
#:
#: 换键之后「id 复用」这一整类缺陷消失，且克隆配置能正确命中（那本就是同一次计算）。
#:
#: 上限 32 条：一次 CLI 调用最多几个候选配置（静态 / 渲染），留足余量且不会长跑泄漏。
_REMEMBERED_REPORTS: dict[tuple[int, int], dict[str, Any]] = {}
_REMEMBERED_LIMIT = 32


def _config_signature(config: dict[str, Any]) -> int:
    """配置里**影响验证结果**的那部分的签名（`extract` 段）。

    ★ 只取 `extract` 是刻意的：验证只读它（mode / fields / item_selector /
      embedded_json / record_grain）。把整个 config 一起哈希会把 `crawl` / `outputs`
      这些无关段也算进去 —— 那只会让缓存更容易失效，不会更正确。
    """
    extract = config.get("extract") if isinstance(config, dict) else None
    try:
        payload = json.dumps(extract, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return 0  # 不可序列化 ⇒ 恒定 0，调用方会当成"签名不同"而重算
    return hash(payload)


def verified_report(config: dict[str, Any], html: str) -> dict[str, Any] | None:
    """取 `analyze_to_config` 已经算过的验证报告；没有则返回 None。

    ★ 为什么值得做：`auto-analyze` 会对同一份 HTML 先 `analyze_to_config`（内部已验证）
      再 `verify_config` 一次，两次都 `parse_html` + 上千次 `select_nodes`。
      实测 84 行页面这一次重复占 0.4 s（整条命令的 2/3）。

    ★ 复用条件**三个都比**：`id(config)` 相同、html 哈希相同、配置签名相同。
      少任何一个都会返回过期结论。
    """
    signature = _config_signature(config)
    if signature == 0:
        # 不可序列化的配置：签名恒 0，无法区分两条不同配置 ⇒ 拒绝复用（fail-closed）。
        return None
    return _REMEMBERED_REPORTS.get((hash(html), signature))


def remember_report(config: dict[str, Any], html: str, report: dict[str, Any]) -> None:
    """登记一份验证报告（供 `verified_report` 复用）。"""
    signature = _config_signature(config)
    if signature == 0:
        # 同 `verified_report`：签名不可靠时不登记，避免张冠李戴。
        return
    if len(_REMEMBERED_REPORTS) >= _REMEMBERED_LIMIT:
        _REMEMBERED_REPORTS.clear()
    _REMEMBERED_REPORTS[(hash(html), signature)] = report


class AutoConfigUnverifiedError(RuntimeError):
    """自动生成的配置在真实页面上采不到任何记录。"""


def _verify_embedded(
    config: dict[str, Any], html: str, spec: dict[str, Any]
) -> dict[str, Any]:
    """在给定 HTML 上试跑「内嵌数据」配置 —— 与 `HTMLProcessor.process` 同一口径。

    ★ 这条门禁是必须的：内嵌数据取值的路径写错**不会报错**，只会每条记录都少一列。
      （第一版我把字段路径又拼了一遍 item_path，试跑得到 0 条 —— 正是这条门禁抓的。）
    """
    from omnicrawler.extraction.embedded_json import (
        extract_embedded_payloads,
        extract_itemlist_payloads,
    )
    from omnicrawler.extraction.extractors import json_path

    extract = config.get("extract", {})
    fields = extract.get("fields", {})
    if not isinstance(fields, dict):
        fields = {}
    filled: dict[str, int] = {str(name): 0 for name in fields}
    source_pattern = str(spec.get("source", ""))
    item_path = str(spec.get("item_path", "$"))

    # ★ 2026-11-27：JSON-LD 的 ItemList 也算内嵌数据（见 embedded_json 模块）。
    #   漏掉它会让"只有 LD 列表"的页面在验证阶段显示 0 条 —— 而 run 时能取到，
    #   那种"分析说不行、运行却可以"的分叉是最难排查的一类。
    payloads = [
        block.payload
        for block in (*extract_embedded_payloads(html), *extract_itemlist_payloads(html))
        if not source_pattern or block.source == source_pattern
    ]
    if not payloads:
        return {"mode": "embedded", "items": 0, "records": 0, "fields": filled}
    payload = max(payloads, key=lambda item: len(json_path(item, item_path)))
    items = json_path(payload, item_path)
    records = 0
    for item in items:
        if not fields:
            records += 1
            continue
        hit = False
        for name, rule in fields.items():
            path = str(rule.get("path", name)) if isinstance(rule, dict) else str(rule)
            if json_path(item, path):
                filled[str(name)] += 1
                hit = True
        if hit:
            records += 1
    return {"mode": "embedded", "items": len(items), "records": records, "fields": filled}


def verify_config(config: dict[str, Any], html: str) -> dict[str, Any]:
    """在给定 HTML 上试跑生成的配置，返回每个字段的实际填充情况。

    这一步是"自动配置"的验收门禁：不验证的推断等于没推断——旧实现会在
    产出 ``0 条记录`` 的配置后照样退出码 0、状态 succeeded，用户拿到空结果
    却看不到任何错误（2026-09-12 场景测试实测）。验证复用**抽取器同一套
    选择器引擎**（``html_tools``），所以结论与真实 run 一致。
    """
    extract = config.get("extract", {})
    embedded_spec = extract.get("embedded_json")
    if isinstance(embedded_spec, dict):
        return _verify_embedded(config, html, embedded_spec)
    if str(extract.get("mode", "")) == "json":
        payload = _maybe_json_payload(html)
        fields = extract.get("fields", {})
        if not isinstance(fields, dict):
            fields = {}
        json_filled: dict[str, int] = {str(name): 0 for name in fields}
        if payload is None:
            return {"mode": "json", "items": 0, "records": 0, "fields": json_filled}

        # 与 JSONProcessor 使用同一个 JSONPath 求值器，并按相同的 paths/path
        # 回退顺序试跑字段。旧实现只要响应能 json.loads 就把 item、record 和
        # 每个字段都伪报为 1，错误 item_path / 字段路径也会通过自动配置门禁。
        from omnicrawler.extraction.extractors import json_field_values, json_path

        items = json_path(payload, str(extract.get("item_path", "$")))
        records = 0
        for item in items:
            if not fields:
                records += 1
                continue
            has_value = False
            for name, rule in fields.items():
                _path, values = json_field_values(item, name, rule)
                if values:
                    json_filled[str(name)] += 1
                    has_value = True
            if has_value:
                records += 1
        return {"mode": "json", "items": len(items), "records": records, "fields": json_filled}

    from omnicrawler.extraction.html_tools import (
        node_attr,
        node_text,
        parse_html_shared,
        select_nodes,
    )

    document = parse_html_shared(html)
    item_selector = str(extract.get("item_selector", "") or "")
    items = select_nodes(document, item_selector) if item_selector else [document]
    fields = extract.get("fields", {})
    filled: dict[str, int] = {str(name): 0 for name in fields}
    records = 0
    for item in items:
        data: dict[str, Any] = {}
        for name, rule in fields.items():
            if not isinstance(rule, dict):
                continue
            selector = str(rule.get("selector", "") or "")
            nodes = select_nodes(item, selector) if selector else [item]
            if not nodes:
                continue
            node = nodes[0]
            # 2026-11-26: 与 extractors._apply_rule 保持**同一口径** ——
            #   count 型字段的值是子元素个数（星级 = N 个 svg）。
            #   这里漏了这条分支，验证报告会显示 评分(0)，而真实 run 能取到；
            #   反过来也会让"验证通过、运行 0 条"的假绿重新出现。
            child_selector = str(rule.get("count_selector") or "")
            value: Any
            if child_selector:
                value = len(select_nodes(node, child_selector))
            else:
                value = node_attr(node, str(rule["attr"])) if rule.get("attr") else node_text(node)
            if value not in (None, ""):
                data[str(name)] = value
                filled[str(name)] += 1
        if data:
            records += 1
    return {"mode": "html", "items": len(items), "records": records, "fields": filled}


def _is_business_field_name(name: str) -> bool:
    """字段名是否**像业务数据**（不是兜底名、也不是导航/链接类）。

    两类「看着有值但不是业务」的字段名：
      · `内容_<tag>` —— 没认出语义（判据在 `result_quality`，那里是唯一真源）；
      · `链接文本` / `链接地址` / `图片地址` —— 认出来了，但那是**导航或装饰**。
    """
    from .result_quality import is_fallback_field_name

    text = str(name or "").strip()
    if not text or is_fallback_field_name(text):
        return False
    return text not in _NAVIGATION_FIELD_NAMES


def _body_text_beyond_chrome(html: str) -> int:
    """页面**在页面框架（aside / nav / footer）之外**的可见文本字符数。

    用于区分两种「列表选到了框架上」：
      · 详情页 —— 框架外有大量正文（商品名/价格/描述），只是重复组落在面包屑上；
      · 空壳页 —— 整页几乎只有导航，没有正文可抓。
    """
    nodes = _parse_dom(html)
    return sum(len(node.text) for node in nodes if not _is_chrome_path(node.css_path))


def _looks_like_detail_page(report: dict[str, Any], items: int, html: str) -> bool:
    """这份「列表」配置是否其实来自一个**详情页**。

    实测（2026-11-27，scrapingcourse 商品详情页）：分析器把重复元素选到了面包屑上，
    字段几乎全空。页框判据正确拦住了它，但错误信息把人引向「去找列表」——
    而用户给的**就是**一个商品页。

    三条同时成立：
      1. 列表项很少（`<= _DETAIL_PAGE_MAX_ITEMS`）；
      2. 填上的**业务字段**不超过 `_DETAIL_PAGE_MAX_FILLED_FIELDS` 个；
      3. 页面在框架之外有足够正文。

    ★ 第 2 条不能写成「全部为 0」：实测该页 `链接文本` 填了 1 条（面包屑链接）。
    ★ 第 3 条不能省：只靠 1+2 会把「只有侧边栏的页面」也叫成详情页。
    """
    if items > _DETAIL_PAGE_MAX_ITEMS:
        return False
    filled = report.get("fields") or {}
    business = [
        name for name, count in filled.items()
        if int(count or 0) > 0 and _is_business_field_name(str(name))
    ]
    if len(business) > _DETAIL_PAGE_MAX_FILLED_FIELDS:
        return False
    return _body_text_beyond_chrome(html) >= _DETAIL_PAGE_MIN_BODY_TEXT


def _check_verified(config: dict[str, Any], html: str) -> dict[str, Any]:
    """试跑生成的配置；采不到足够记录即抛错（不再静默产出不可用配置）。

    三道门槛（前两条 2026-09-13 新增，起因是实测 scrapeme.live 首页"商品其实在 ``/shop/``"）：

    1. **容器落在页面框架（导航 / 侧边栏 / 页脚）⇒ 判为"没找到列表"**。旧实现会产出
       一份指向 ``aside.sidebar > a`` 的配置并"试跑通过"（4 条记录）——用户拿到的是侧边栏。
    2. **列表项过少 ⇒ 同样判为"没找到列表"**。已写入 ``item_selector`` 却只匹配到 1–2 个
       元素，那不是"一个很小的列表"，而是容器选错了；旧逻辑在 ``items <= 2`` 时把门槛
       降到 1，于是 1 条也放行。
       ⚠️ **单页 / 单对象模式不适用前两条**：没有 ``item_selector`` 时 ``items`` 恒为 1
       （整页即"一个对象"），那是另一种模式，不是选错容器。
    3. 门槛不是"至少 1 条"——列表页只采到 1 条通常说明容器/字段选错了（例如 10 条里
       只有 1 条命中），所以有多个列表项时要求至少 2 条。
    """
    report = verify_config(config, html)
    items = int(report.get("items") or 0)
    # 内嵌数据链路：记录来自 <script> 里的 SSR 载荷，DOM 里**本来就没有列表**，
    # 所以下面"容器落在页面框架 / 列表项过少"两条判据都不适用（它们判的是 DOM 形态）。
    # 这不是"放宽"—— 记录数、字段填充率仍按同一条 floor 判，取不到照样红。
    embedded_mode = bool(config.get("extract", {}).get("embedded_json"))
    extract = config.get("extract", {})
    empty = ", ".join(f"{k}({v})" for k, v in report["fields"].items()) or "（无字段）"

    item_selector = str(extract.get("item_selector", "") or "")
    detail = _product_detail_fields(_parse_dom(html)) if extract.get("record_grain") == "detail" else []
    verified_detail = bool(detail) and items == 1 and detail[0]["selector"] == item_selector
    is_html_list = (
        str(extract.get("mode", "")) != "json"
        and bool(item_selector)
        and not verified_detail
        and not embedded_mode
    )

    # 3. 容器落在**页面框架**（导航 / 侧边栏 / 页脚）里 ⇒ 那不是业务列表。
    #    实测（本轮复现）：只含侧边栏链接的页面会产出一份指向 `aside.sidebar > a` 的配置并
    #    "试跑通过"（4 条记录）—— 用户拿到的是侧边栏，不是商品列表。与其如此，不如明确报错。
    #    判据复用打分层已有的 `_is_chrome_path`（_CHROME_TOKENS = aside / nav / footer），
    #    作用面很窄：真正的业务列表极少落在这些容器里；真落在里面时下面的建议给出出路。
    if is_html_list and _is_chrome_path(item_selector):
        raise AutoConfigUnverifiedError(
            "未识别出列表：只在页面框架（导航 / 侧边栏 / 页脚）里找到重复元素。"
            f"\n  item_selector = {item_selector}"
            f"\n  字段填充情况 = {empty}"
            # ★ 2026-11-27：把「这更像详情页」这条判断说出来。
            #   实测（scrapingcourse 商品详情页）：分析器把重复元素选到了**面包屑**上，
            #   字段几乎全空。错误信息只说"在页面框架里找到重复元素"，用户会去找列表 ——
            #   而这个页面**本来就不该按列表抓**。
            + (
                (
                    "\n  注意：这个页面看起来是**详情页**（单个商品/文章），不是列表页。"
                    "它不该按列表抓 —— 可用 `omnicrawler auto-analyze --always-browser` "
                    "或手工改成单页（`source.kind: static_html` + 直接指定字段选择器）。"
                )
                if _looks_like_detail_page(report, items, html)
                else ""
            )
            + "\n  建议：先确认目标 URL 就是列表页（商品列表常在 /shop、/products 等路径下，"
            "首页往往只有导航与侧边栏）；若该页面确实有列表但结构不常规，"
            "请用 `omnicrawler visual-select` 手动圈选字段。"
        )

    if is_html_list and items < _MIN_LIST_ITEMS:
        raise AutoConfigUnverifiedError(
            f"未识别出列表：`item_selector` 只匹配到 {items} 个元素"
            f"（少于 {_MIN_LIST_ITEMS} 个），不构成列表。"
            f"\n  item_selector = {item_selector}"
            f"\n  字段填充情况 = {empty}"
            "\n  建议：先确认目标 URL 就是列表页（商品列表常在 /shop、/products 等路径下，"
            "首页往往只有导航与侧边栏）；若确有列表但结构不常规，可用 "
            "`omnicrawler visual-select` 手动圈选字段，或 `omnicrawler templates inspect <URL>` 查看识别结果。"
        )

    floor = 1 if items <= 2 else 2
    if report["records"] >= floor:
        return report

    # 说清"到底识别到了什么"：没有 item_selector 时 items 恒为 1（整页即一个对象），
    # 说成"识别出 1 个列表项"会误导排查方向。
    scope = (
        f"识别出 {items} 个列表项，至少需要 {floor} 条"
        if item_selector
        else "未识别出列表容器，已按整页单对象模式试跑"
    )
    raise AutoConfigUnverifiedError(
        f"自动分析未能产出可用配置：在目标页面上试跑只得到 {report['records']} 条记录（{scope}）。"
        f"\n  item_selector = {extract.get('item_selector', '') or '（未识别出列表容器）'}"
        f"\n  字段填充情况 = {empty}"
        "\n  建议：该页面可能是 JS 动态渲染、需要登录，或列表结构不常规——"
        "可改用 `omnicrawler templates inspect <URL>` 查看站点识别结果，"
        "或 `omnicrawler visual-select` 手动圈选字段。"
    )


def _embedded_config(
    records: Any,
    html: str,
    url: str,
    project_name: str,
    *,
    advisories: list[str] | None = None,
) -> dict[str, Any] | None:
    """把"页面内嵌 SSR 数据里的记录集合"翻译成一份可运行的配置。

    与 `_json_configs`（纯 API 地址）的差别：

    * `source.kind` 仍是 `static_html` —— 抓的是**这个 HTML 页面本身**，不是另一个 API 地址；
    * 取值走 `extract.mode: html` + `source: embedded_json` 的字段规则，
      所以同一次运行里"列表 DOM 的字段"和"内嵌数据的字段"可以用同一套选择器配置共存；
    * 页面带上分页信号时仍按 crawl 处理（内嵌数据只解释"这一页的记录"，翻页照旧）。

    返回 None 表示"内嵌数据不足以生成配置"（例如只有 1 条且字段太少），
    调用方应当继续走原来的报错路径 —— 不静默降级成半份配置。
    """
    if records.count <= 0 or not isinstance(records.sample, dict):
        return None
    # 单条记录 + 少量字段：多半是"某条记录内部的一个数组"，不是列表。
    # 这与 `_MIN_LIST_ITEMS` 是同一条纪律（宁可不产出，也不给一条假列表）。
    if records.count < _MIN_LIST_ITEMS and records.item_path != "$":
        return None

    fields, notes = _json_fields(records.sample)
    if not fields:
        return None
    # ★ 2026-11-27：schema.org 的**结构元数据**不是业务字段。
    #   实测 JSON-LD ItemList 条目：`@type` / `position` 各占一列，全是同一个值，
    #   用户拿到的是两列噪声，还得自己删。只去这两类（`@` 前缀 + `position`），
    #   不按名字猜别的 —— 一个真叫 position 的业务字段在 PDA 场景里是可能的。
    dropped = [
        name for name in fields
        if str(name).startswith("@") or str(name) == "position"
    ]
    if dropped:
        fields = {name: rule for name, rule in fields.items() if name not in dropped}
        notes.append(
            "以下 JSON-LD 结构元数据不是业务字段，已略过：" + "、".join(dropped)
        )
    if not fields:
        return None

    # 字段规则改写成 embedded_json 来源。
    #
    # ★ 路径语义必须与 `JSONProcessor` **一致**：那里字段路径是**相对记录**的
    #   （`json_path(item, rule.path)`），记录由 `item_path` 选出来。所以这里
    #   字段路径**不能**再拼一遍 item_path —— 拼上去会变成
    #   `$.props.pageProps.products[*].props.pageProps.products[*].id`，
    #   永远取不到值（而且验证阶段就会 0 条）。`_embedded_config` 另有门禁：
    #   拼错时 `_check_verified` 立刻判红，不会静默交付。
    embedded_fields: dict[str, Any] = {}
    for name, rule in fields.items():
        path = str(rule.get("path", name))
        embedded_fields[str(name)] = {
            "source": "embedded_json",
            # ★ record_level=true 是**关键**：不加它这些字段会被当成"整页级数据"，
            #   于是只取一次、单独成一条 document 记录 —— 列表一行都拿不到。
            #   判据见 `extractors.is_embedded_relative_rule`。
            "record_level": True,
            "path": path,
            "desc": f"内嵌数据: {name}",
        }

    config: dict[str, Any] = {
        "project": {"name": project_name},
        "source": {"kind": "static_html", "seeds": [url]},
        "crawl": {"max_pages": 1},
        "http": {"user_agent": user_agent("+bot"), "respect_robots": True},
        "extract": {
            "mode": "html",
            "embedded_json": {
                "item_path": records.item_path,
                "source": records.source,
            },
            "fields": embedded_fields,
        },
        "outputs": {"jsonl": True, "csv": True, "xlsx": True},
    }
    if advisories is not None:
        advisories.extend(describe_choice(records, url))
        advisories.extend(notes)
    return config


def analyze_to_config(
    html: str,
    url: str = "",
    project_name: str = "auto_task",
    *,
    rendered: bool = False,
    force_browser: bool = False,
    scroll_rounds: int = 0,
    item_path_override: str = "",
    advisories: list[str] | None = None,
) -> dict[str, Any]:
    """分析页面并直接生成符合 core/config.py 契约的 OmniCrawler 配置。

    Args:
        html: 用于分析的页面 HTML。
        url: 真实页面地址（占位地址不允许）。
        rendered: 这份 HTML 是否来自浏览器渲染。**决定生成的 `source.kind`。**
        force_browser: 显式强制浏览器抓取（判定失手时的逃生阀）。
        scroll_rounds: >0 时产出浏览器滚动动作（内容随滚动追加的页面，走查 R3.2）。
        item_path_override: 用户显式指定的 JSON 记录路径（``--item-path``），
            跳过自动打分；**只对 JSON 载荷生效**，未生效时如实写进 `advisories`。
        advisories: 传入列表则把面向用户的提醒（候选路径、未展开的嵌套等）追加进去。
            ★ 这些提醒是「拿不太准 / 有东西没展开」的如实告知，不是日志。

    Raises:
        ValueError: 未提供真实 URL（占位符不允许）或契约核验失败时抛出。
        AutoConfigUnverifiedError: 生成的配置在真实页面上采不到记录时抛出。
    """
    url = (url or "").strip()
    if not url or url.startswith("file://"):
        raise ValueError("自动配置需要真实页面 URL：占位地址（如 file:///placeholder）不能通过校验，请补充 URL")

    # 先判 JSON/API 载荷：纯 API 地址走 rest + json 链路，不进 HTML 分析
    payload = _maybe_json_payload(html)
    if payload is not None:
        json_config = _json_configs(
            payload,
            url,
            project_name,
            advisories=advisories,
            item_path_override=item_path_override,
        )
        if json_config is not None:
            remember_report(json_config, html, _check_verified(json_config, html))
            return json_config
        if item_path_override and advisories is not None:
            advisories.append(
                f"--item-path={item_path_override} 已给出，但该响应生成不出 JSON 配置"
                "（样本里没有可用字段），已回退到 HTML 分析"
            )
    elif item_path_override and advisories is not None:
        advisories.append(
            f"--item-path={item_path_override} 只对 JSON 载荷生效，本页不是 JSON，该参数未生效"
        )

    analysis = analyze_page(html, url)

    # ★ 2026-11-27：**DOM 里没有列表，不代表没有数据**。
    #
    #   现代前端（Next.js / Nuxt / Gatsby）把整页数据内嵌在 <script type="application/json">
    #   里，DOM 只剩一个空挂载点。实测这类页面走结构分析得到
    #   page_type=single / patterns=0 / fields=[] ⇒ 直接抛"未识别出列表"，
    #   而数据其实**就在同一份 HTML 里**。用户只好去开浏览器渲染（慢一个数量级）。
    #
    #   判定顺序很重要：**只有 HTML 结构确实给不出列表时才看内嵌数据**。
    #   反过来的话，一个既有 DOM 列表又有 SSR 载荷的站点会突然换成 JSON 链路，
    #   选择器配置、分页语义、字段命名全部变样 —— 那不是优化，是破坏既有行为。
    # ★ 2026-11-27：判据从「DOM 完全没字段」放宽到「**DOM 里没有列表**」。
    #
    #   放宽的理由是实测出来的：一个只在 JSON-LD `ItemList` 里给出列表的页面，
    #   DOM 分析会产出"只有一个 `标题_1`（取值是页面大标题）"的配置 ——
    #   `analysis.fields` 非空，于是旧判据直接放过，**用户拿到一份没有业务记录的配置**。
    #
    #   但放宽必须加两条闸，否则会把正常页面改坏：
    #     · 只认**真列表**（>= _MIN_LIST_ITEMS 条），单对象页不换链路；
    #     · `page_type == "detail"` 时不换 —— 详情页的"一行"就是整页，那是正确的形态。
    has_dom_list = bool(
        next((f for f in analysis.fields if f.get("is_container")), None)
    ) or analysis.page_type == "detail"
    if not analysis.fields or not has_dom_list:
        embedded = find_embedded_records(html, url)
        if embedded is not None:
            embedded_config = _embedded_config(
                embedded, html, url, project_name, advisories=advisories
            )
            if embedded_config is not None:
                remember_report(embedded_config, html, _check_verified(embedded_config, html))
                return embedded_config

    fields_dict: dict[str, Any] = {}
    item_selector = ""
    for f in analysis.fields:
        if f.get("is_container"):
            item_selector = str(f["selector"])
            continue
        name = f["name"]
        rule: dict[str, Any] = {"selector": f["selector"]}
        attribute = f.get("attribute") or "text"
        if attribute not in ("", "text"):
            rule["attr"] = attribute
        if f.get("all"):
            rule["all"] = True
        if f.get("regex"):
            rule["regex"] = f["regex"]
        # 走查 R3.6：值写在 class 名里时，取到 `class` 还要映射（`Three` → 3）
        if f.get("value_map"):
            rule["value_map"] = f["value_map"]
        # 2026-11-26: 有的字段值是**子元素个数**（星级渲染成 N 个 svg）。
        #   只写 attr 取不到东西，必须把计数选择器一起带下去。
        if f.get("count_selector"):
            rule["count_selector"] = f["count_selector"]
        if f.get("examples"):
            rule["examples"] = f["examples"]
        fields_dict[name] = rule

    # 走查 R3.1：**只在真需要时才用浏览器**。
    #
    # 旧实现无条件写 `source.kind: browser` + playwright。实测（0.13.0）静态站点也因此
    # 全程走浏览器（60 页 98s）；另一例在浏览器路径下 600s 超时未完成。
    # 而同一页面上 `templates inspect` 早已判出 `dynamic: false`、`browser_recommended: false`、
    # `pagination: ["next-link"]` —— 判断是有的，只是没接进这条路径。
    #
    # 判据不是"页面看起来动态"，而是**这份配置是从哪份 HTML 得出的**：
    #   · 静态 HTML 就足以得到可用配置 ⇒ 运行期也用静态抓取（`rendered=False`）
    #   · 只有渲染后的 HTML 才得到配置   ⇒ 运行期必须用浏览器（`rendered=True`）
    # 这样"分析用什么、运行就用什么"，不会出现「分析靠渲染、运行靠静态」的错配。
    #
    # ★ 静态路径还要分两步走（第一版只写 `static_html`，实测**立刻回归**）：
    #   `static_html` **不参与链接发现**（`sources.py` 的 `can_crawl` 不含它），
    #   于是同一站点只抓到 1 页 20 条（浏览器路径是 60 页 577 条）。
    #   需要翻页/进详情 ⇒ 用 `crawl`（静态 HTTP 抓取 + 链接发现，`render` 仅 browser 为真）；
    #   确实是单页无链接可跟 ⇒ 才用 `static_html`。
    # `force_browser` 是显式逃生阀：判定失手时仍可强制走浏览器。
    # 走查 R3.2：内容随滚动追加 ⇒ 必须用浏览器，并产出滚动动作。
    # 滚动是**唯一**被自动生成的交互：不改服务端状态、不需要选择器、轮数有界；
    # 点击/表单/iframe 一律只给告警并指向 record-actions（见 _interaction_advice）。
    use_browser = force_browser or rendered or scroll_rounds > 0
    if use_browser:
        source_kind = "browser"
    elif analysis.page_type == "detail":
        source_kind = "static_html"
    elif item_selector or analysis.pagination:
        source_kind = "crawl"  # 需要跟随链接（翻页 / 详情页）
    else:
        source_kind = "static_html"

    config: dict[str, Any] = {
        "project": {"name": project_name},
        "source": {"kind": source_kind, "seeds": [url]},
        "crawl": {"max_pages": 200},
        "http": {"user_agent": user_agent("+bot"), "respect_robots": True},
        "extract": {"mode": "html", "fields": fields_dict},
        "outputs": {"jsonl": True, "csv": True, "xlsx": True},
    }
    if analysis.page_type == "detail" and any(field.get("record_grain") == "detail" for field in analysis.fields):
        config["extract"]["record_grain"] = "detail"
        config["crawl"]["max_pages"] = 1
    # 走查 R5.2：分页信号此前**只**用来决定 `source_kind`，检测结果被丢掉 ——
    # 用户拿到 `source.kind: crawl` 却没有任何翻页配置，以为"翻页被处理了"。
    # 现在翻译成 `core/pagination.py` 契约里的形状写进配置；翻译不了时**不写假配置**，只给建议。
    pagination, pagination_notes = _pagination_config(html, analysis.pagination)
    if pagination:
        config["source"]["pagination"] = pagination
    if analysis.pagination and analysis.pagination.get("type") == "next_link":
        config["source"]["follow_xpath"] = str(analysis.pagination.get("xpath") or "")
        # ★ 2026-11-26 修正：下一页链上**每一页都比上一页深一层**，而 `crawl.max_depth`
        #   默认是 3 ⇒ 只写 follow_xpath 而不抬深度，翻页会在第 4 页**静默停住**，
        #   而 `crawl.max_pages` 还写着 30/200。实测（books.toscrape.com）：
        #   同一条配置只改 max_depth（3→50），交付从 4 页 80 条变成 30 页 600 条。
        #   本项目自己的 `templates/generic/next_link_pagination.yaml` 早就写成
        #   `max_depth: 100` —— 生成器没跟上这个口径。
        #   上界取配置校验的 0–100（`core/config.py`），与页数预算取小者：
        #   深度不需要超过"最多能翻多少页"。
        budget = int(config["crawl"].get("max_pages") or 0)
        config["crawl"]["max_depth"] = max(0, min(100, max(budget, 1)))
    if "链接地址" in fields_dict:
        config["extract"]["deduplicate_by"] = ["链接地址"]
    if advisories is not None:
        advisories.extend(pagination_notes)
    if use_browser:
        actions: list[dict[str, Any]] = []
        if scroll_rounds > 0:
            actions = [
                {"action": "wait_ms", "value": "1500"},
                {"action": "scroll_bottom", "times": scroll_rounds, "pause_ms": "1000"},
            ]
        config["browser"] = {"engine": "playwright", "headless": True}
        if actions:
            config["browser"]["actions"] = actions
    if item_selector:
        config["extract"]["item_selector"] = item_selector

    # ★ 2026-11-27：把验证结果**留在配置对象旁边**，避免调用方再跑一遍。
    #   实测 `auto-analyze` 这条路上，同一份 HTML 被 `parse_html` 两次、
    #   `select_nodes` 上千次 —— 而两次输入完全相同，结果必然相同。
    #   配置是 dict（要原样写进 YAML），所以结果挂在**模块级**弱引用表里，
    #   以 id(config)+html 的摘要为键；调用方用 `verified_report()` 取。
    remember_report(config, html, _check_verified(config, html))
    return config


# ── CLI ────────────────────────────────────────────────────────────────

def align_requested_fields(
    fields: dict[str, Any], requested: list[str], multiple: list[str],
) -> dict[str, Any]:
    # ★ 2026-11-26 扩充：需求里的**同义说法**不等于「字段不存在」。
    #   实测事故：用户说「抓取所有书的书名、价格和评分」，站点生成的字段叫「标题」，
    #   于是整条命令以 `需求字段没有可靠规则：书名` 失败 —— 而 `书名` 就是 `标题`。
    #   这条错误说的是「你说的东西页面上没有」，实际是「我们不认识这个说法」。
    #   ★ 但**不能**改成"找不到就忽略"：那会把用户要的字段静默丢掉（既有契约
    #   `test_missing_goal_fields_are_rejected_before_success` 守着这一点）。
    #   所以只扩同义词表，真正的缺字段仍然报错。
    aliases = {
        # 「国家名称」这类：表格站把主列叫「标题」。实测 scrapethissite 国家表
        # 生成的字段是 {标题, 首都, 人口, 面积}，而需求写「国家名称」⇒ 整条失败。
        # 2026-11-26: HTML 表格的表头常是英文原标题（Team Name / Year / Wins），
        #   而需求写中文。与前面「中文说法 → 英文原键」同一条思路。
        "球队名称": ("Team Name", "队名", "名称", "标题"),
        "队名": ("Team Name", "队名", "名称"),
        "年份": ("Year", "年份", "日期"),
        "胜场": ("Wins", "胜场"),
        "负场": ("Losses", "负场"),
        "进球": ("Goals For (GF)", "GF", "进球"),
        "失球": ("Goals Against (GA)", "GA", "失球"),
        "国家名称": ("国家", "名称", "标题"),
        "国名": ("国家", "名称", "标题"),
        "书名": ("标题", "名称"),
        "商品名": ("标题", "名称"),
        "名称": ("名称", "标题"),
        "标题": ("标题", "名称"),
        # 2026-11-26: 评论类需求的常见说法（web-scraping.dev/reviews 实测）
        "评论内容": ("正文", "内容", "评论"),
        "评论": ("正文", "内容", "评论"),
        "评价内容": ("正文", "内容"),
        "语录": ("正文", "内容"),
        "引文": ("正文", "内容"),
        "名言": ("正文", "内容"),
        "正文": ("正文", "内容"),
        "内容": ("正文", "内容"),
        "售价": ("价格",),
        "价钱": ("价格",),
        "单价": ("价格",),
        "星级": ("评分",),
        "打分": ("评分",),
        "作家": ("作者",),
        "著者": ("作者",),
        "分类": ("标签", "分类"),
        "类别": ("标签", "分类"),
        "标签": ("标签", "分类"),
        "库存": ("库存状态",),
        # 2026-11-26: 「链接」有两种合理落点 —— 详情页 URL（链接地址）或锚文本
        #   （链接文本）。只映射前者时，纯文本链接列的页面会整条失败。
        "链接": ("链接地址", "链接文本"),
        "网址": ("链接地址", "链接文本"),
        "url": ("链接地址", "链接文本"),
        "封面": ("图片地址",),
        "图片": ("图片地址",),
        # ==== 2026-11-26 扩充：用户实测里出现过的口语说法 ====
        # 判据：**只收真实出现过的**，不凭想象堆砌（凭想象堆的词表会在留出检验里
        # 露出原形 —— 我上一轮实测：自编词表 96%，held-out 只有 41%）。
        "费用": ("价格",),
        "金额": ("价格",),
        "分数": ("评分",),
        "好评度": ("评分",),
        "在不在售": ("库存状态",),
        "有没有货": ("库存状态",),
        "题名": ("标题",),
        "标题文字": ("标题",),
        "人数": ("人口",),
        "居民数": ("人口",),
        "占地面积": ("面积",),
        "首府": ("首都",),
        "介绍": ("描述",),
        "说明": ("描述",),
        "简介": ("描述",),
        "留言": ("正文",),
        "全文": ("正文",),
        "发布日": ("日期",),
        "发布时刻": ("日期",),
        "手机号": ("电话",),
        "联系电话": ("电话",),
        "邮件": ("邮箱",),
        "email": ("邮箱",),
        "关键词": ("标签",),
        "种类": ("分类",),
        "货号": ("编号",),
        "sku": ("编号",),
        "谁写的": ("作者",),
        "所在地": ("地址",),
        "位置": ("地址",),
        "详细地址": ("地址",),

        # ★ 2026-11-26（公开 API 清单实测）：JSON 载荷的字段名常是**英文原键**
        #   （`first_name` / `last_name` / `email`），而需求写中文。实测 regres：
        #   站点字段 {编号, 邮箱, first_name, last_name, avatar}，需求「用户姓名」⇒ 整条失败。
        #   这里只补"中文说法 → 英文原键"这一层，键名本身不改（下游按原键读取）。
        "姓名": ("姓名", "name", "full_name", "first_name", "名称"),
        "全名": ("full_name", "姓名", "name", "first_name"),
        "用户名": ("username", "name", "姓名"),
        "邮箱": ("email", "邮箱"),
        "头像": ("avatar", "图片地址"),
        "电话": ("phone", "电话"),
        "手机": ("phone", "电话"),
        "编号": ("id", "编号"),
        "ID": ("id", "编号"),
        "详情链接": ("链接地址", "url", "链接"),
        "详情页": ("链接地址", "url", "链接"),
    }
    def _candidates(name: str) -> tuple[str, ...]:
        """先查同义词表；查不到再按**语义后缀**退一次。

        ★ 2026-11-26：只顾着枚举同义词是治不完的 —— 用户会说「**宝可梦**名称」
        「**用户**姓名」「**商品**详情链接」，前缀是站点专名，千变万化。
        真正稳定的是**后缀**（名称 / 姓名 / 链接 / 价格 …）。
        所以表里查不到时，按后缀再试一次；仍查不到才算"真的没有"。
        这不会退化成"找不到就忽略" —— 见文件里那条既有契约。
        """
        known = aliases.get(name)
        if known:
            return known
        # 2026-11-26: 别名表**包含关系**再试一次（`邮箱地址` 含 `邮箱`）。
        #   实测 held-out：「邮箱地址」「图片链接」这类「基础词 + 修饰」的说法
        #   逐字查表永远差一个字。★ 只做**包含**不做相似度 —— 相似度会把
        #   「卡片标题」配到「正文」，那是跨语义的猜测。
        for key, targets in aliases.items():
            if len(key) >= 2 and key in name:
                return (*targets, name)
        # 反向：用户说的更短（`图片` vs 表里的 `图片链接`）
        for key, targets in aliases.items():
            if len(name) >= 2 and name in key:
                return (*targets, name)
        return (name,)
        suffix_rules = (
            ("名称", ("名称", "标题")),
            ("姓名", ("姓名", "name", "full_name", "first_name", "名称")),
            ("链接", ("链接地址", "链接", "url")),
            ("价格", ("价格",)),
            ("评分", ("评分",)),
            ("作者", ("作者",)),
            ("日期", ("日期",)),
            ("标题", ("标题", "名称")),
            ("邮箱", ("email", "邮箱")),
        )
        for suffix, targets in suffix_rules:
            if name.endswith(suffix):
                return (*targets, name)
        return (name,)

    selected: dict[str, Any] = {}
    missing = []
    for name in requested:
        match = next((candidate for candidate in _candidates(name) if candidate in fields), None)
        if match is None:
            missing.append(name)
            continue
        selected[name] = dict(fields[match])
        selected[name]["required"] = True
        if name in multiple:
            selected[name]["all"] = True
            selected[name].pop("join", None)
    if missing:
        # 2026-11-26：别名与后缀都不中时，**再按相似度试一次**。
        #   实测：用户说「卡片标题」，页面只有「正文」；说「名字」，页面只有「内容_span」。
        #   这类跨语义的说法靠枚举同义词永远治不完。用一次相似度推荐，
        #   命中就采用并**明确写出替换成了哪个**（不静默替换）。
        fuzzy_hits: dict[str, str] = {}
        still_missing: list[str] = []
        for name in missing:
            guess = suggest_closest_field(name, list(fields))
            if guess:
                fuzzy_hits[name] = guess
            else:
                still_missing.append(name)
        for name, guess in fuzzy_hits.items():
            selected[name] = dict(fields[guess])
            selected[name]["required"] = True
            selected[name]["_matched_field"] = guess
            if name in multiple:
                selected[name]["all"] = True
                selected[name].pop("join", None)
        if still_missing:
            available = "、".join(sorted(fields))
            raise ValueError(
                "需求字段没有可靠规则：" + "、".join(still_missing)
                + f"（这个页面能取到的字段是：{available}；请改成其中之一，或去掉该项）"
            )
    return selected or fields


def apply_task_goal(config: dict[str, Any], settings: dict[str, Any]) -> None:
    if settings.get("unsupported"):
        raise ValueError("需求仍有未支持的自动操作：" + "、".join(settings["unsupported"]))
    config["crawl"]["max_pages"] = int(settings["max_pages"])
    config["extract"]["fields"] = align_requested_fields(
        config["extract"]["fields"], list(settings.get("fields", [])),
        list(settings.get("multi_value_fields", [])),
    )
    # 2026-11-26：字段名被**相似度匹配**替换过时要显式说出来。
    #   静默改用户的话等于撒谎 —— 用户以为抓的是「卡片标题」，实际抓的是「正文」。
    substitutions = {
        name: rule.get("_matched_field")
        for name, rule in (config["extract"].get("fields") or {}).items()
        if isinstance(rule, dict) and rule.get("_matched_field")
    }
    for rule in (config["extract"].get("fields") or {}).values():
        if isinstance(rule, dict):
            rule.pop("_matched_field", None)   # 契约里不许留内部键
    if not all(name in config["extract"]["fields"] for name in config["extract"].get("deduplicate_by", [])):
        config["extract"].pop("deduplicate_by", None)
    config["outputs"] = {key: key in {"jsonl" if item == "json" else item for item in settings["output_formats"]}
                         for key in ("xlsx", "csv", "jsonl")}
    # 2026-11-26：相似度替换要落在**最终**的 config["task"] 里（上面那行会整体覆盖）。
    config["task"] = {
        "requested_fields": list(settings.get("fields", [])),
        "multi_value_fields": list(settings.get("multi_value_fields", [])),
    }
    if substitutions:
        config["task"]["field_substitutions"] = substitutions


def _has_embedded_records(config: dict[str, Any] | None) -> bool:
    """这份配置是不是走"页面内嵌 SSR 数据"链路。

    ★ 用途只有一处：让 `main()` 的 `weak` 判定知道「这类页面本来就没有 DOM 列表」。
      不这么写的话，SSR 页面会被判成"静态结果弱"，白跑一次浏览器渲染 ——
      而那正是这条链路要省的（实测渲染一趟 10s+）。
    """
    if not isinstance(config, dict):
        return False
    spec = (config.get("extract") or {}).get("embedded_json")
    return isinstance(spec, dict) and bool(spec.get("item_path"))


def _analysis_browser_reason(result: Any) -> str:
    from omnicrawler.extraction.extractors import decode_body
    from omnicrawler.fetching.routing import needs_browser

    browser, reason = needs_browser(result)
    if browser:
        return reason
    if "html" not in result.content_type and result.content_type:
        return ""
    html = decode_body(result)
    if not re.search(r"<script\b", html, re.I):
        return ""
    analysis = analyze_page(html, result.final_url)
    top = analysis.patterns[0] if analysis.patterns else None
    if analysis.page_type not in {"detail", "table"} and (
        top is None or top.count < 3 or _is_chrome_path(top.css_path)
    ):
        return "静态内容未形成可用业务列表，存在脚本，需浏览器补充确认"
    return ""


# ★ 2026-11-29 删除了两个零调用方函数，保留它们的结论：
#
# 1) _build_probe_config(url)：为自动分析构造最小 AppConfig。真正的构造
#    在 sources/site_inspector.py 与 GUI worker 里各自完成，这里那份是重复实现。
#
# 2) _fetch_html(url)：抓单页供自动分析。旧实现只依赖可选第三方
#    crawl4ai，在本机对 news.ycombinator.com / scrapethissite.com /
#    webscraper.io / demo.opencart.com / pixelscan.net 等站点稳定抛
#    ACS-GOTO 导航错误，而错误被吞掉：命令退出码 0、不产出任何文件、
#    用户只看到一屏第三方库源码堆栈。改造后被 sources/site_inspector.py
#    的 fetch_analysis_page 取代 —— 自有 HTTP/浏览器栈是一等公民，这条结论仍然成立
#    （见 fetching/page_probe.py 的模块说明）。


def _plain_sample_text(node: Any) -> bool:
    """DOM evidence only: reject child markup and explicit or inherited visibility ambiguity."""
    from omnicrawler.extraction.html_tools import node_attr

    if len(node.contents) != 1 or not isinstance(node.contents[0], str):
        return False
    for _ in range(32):
        if node is None:
            return True
        tag = getattr(node, "name", None) or getattr(node, "tag", None)
        if tag in {"template", "script", "noscript", "head", "details", "dialog", "svg", "canvas", "select", "object"}:
            return False
        if any(node_attr(node, flag) is not None for flag in ("hidden", "style", "inert", "aria-hidden")):
            return False
        node = node.parent
    return False


def _sample_columns(
    config: dict[str, Any], html: str, requested: list[str],
) -> tuple[list[str], dict[str, list[str]]] | None:
    """Only comparable list rows with exact, single-valued business fields. Never join rows."""
    from omnicrawler.extraction.extractors import _apply_rule
    from omnicrawler.extraction.html_tools import node_attr, parse_html_shared, select_nodes

    extract = config["extract"]
    if extract.get("mode") != "html" or extract.get("record_grain") or extract.get("embedded_json"):
        return None
    document = parse_html_shared(html)
    if select_nodes(document, "style") or any(
        "stylesheet" in (node_attr(link, "rel") or "").casefold().split()
        for link in select_nodes(document, "link")
    ):
        return None
    items = select_nodes(document, extract["item_selector"])
    if not 3 <= len(items) <= 64:
        return None
    ids = [node_attr(item, "id") or "" for item in items]
    if len(set(ids)) != len(items) or not all(key.strip() for key in ids):
        return None
    fields = extract["fields"]
    columns: dict[str, list[str]] = {}
    for name in requested:
        try:
            rule = align_requested_fields(fields, [name], [])[name]
        except ValueError:  # No rule at all; never substitute an unrelated column.
            continue
        # Don't upgrade aliases, similarity guesses, defaults, or compound/transform rules.
        if (name not in fields or rule != {**fields[name], "required": True}
                or set(rule) - {"selector", "examples", "required"}
                or not re.fullmatch(r"[a-zA-Z][\w-]*(?:\.[\w-]+)*", rule.get("selector") or "")):
            return None
        values: list[str] = []
        for item in items:
            nodes = select_nodes(item, rule["selector"])
            if len(nodes) != 1 or nodes[0].parent is not item or not _plain_sample_text(nodes[0]):
                return None
            value, trace = _apply_rule(item, rule)
            if (trace.get("matches") != 1 or not isinstance(value, str) or not value.strip()
                    or value.casefold() in {"-", "—", "--", "...", "…", "n/a", "null", "tbd", "暂无", "加载中"}
                    or "{{" in value or "${" in value):
                return None
            values.append(value)
        if len(set(values)) <= 1:
            return None
        columns[name] = values
    return ids, columns


def _requested_route_reason(
    winner: dict[str, Any], winner_html: str, other: dict[str, Any], other_html: str,
    settings: dict[str, Any], url: str,
) -> str:
    """Rescue an otherwise rejected one-page request, not a general routing policy."""
    names = settings.get("fields")
    if (not names or len(names) > 8 or settings.get("url") != url or settings.get("max_pages") != 1
            or settings.get("multi_value_fields") or settings.get("unsupported")
            or any(settings.get(flag) for flag in (
                "post_processing", "download_files", "process_pdf", "monitor_changes", "requires_wizard",
            ))
            or not all(_is_business_field_name(name) for name in names)):
        return ""
    selector = winner["extract"].get("item_selector")
    if not selector or selector != other["extract"].get("item_selector"):
        return ""
    if not all(name in other["extract"]["fields"] for name in names):
        return ""
    if all(name in winner["extract"]["fields"] for name in names):
        return ""
    for config, page in ((winner, winner_html), (other, other_html)):
        if (config["source"].get("seeds") != [url] or len(page) > 1_000_000
                or set(_interaction_signals(page)) - {"js_pagination"}):
            return ""
    before = _sample_columns(winner, winner_html, names)
    after = _sample_columns(other, other_html, names)
    if not before or not after or before[0] != after[0]:
        return ""
    ids, existing = before
    measured = after[1]
    if (not existing or set(existing) == set(names) or set(measured) != set(names)
            or not any(len(set(values)) == len(ids) for values in existing.values())
            or any(measured[key] != values for key, values in existing.items())):
        return ""
    return (f"按需求字段逐行复核：同页 {len(ids)} 行，已匹配列保留原值，"
            f"通用首选缺列，改选 {len(measured)}/{len(names)} 列均有值的样本。"
            "未增加探测，仅验证本页，不代表后续页覆盖。")


def _same_page_sample(result: Any, url: str) -> bool:
    return bool(result.status == 200 and getattr(getattr(result, "request", None), "url", None) == result.final_url == url)


def _fetch_rendered(url: str) -> tuple[str, bool]:
    """只用浏览器栈渲染抓取一页，返回 HTML 和是否有同页凭据。

    静态 HTML 里没有可用列表时（SPA / JS 渲染站点：scrapeme.live 首页、
    quotes.toscrape.com/js 等）用它拿到渲染后的 DOM 再分析。生成的配置本就是
    ``source.kind=browser``，因此"分析用渲染结果 + 运行用浏览器"两者一致。
    """
    from omnicrawler.extraction.extractors import decode_body
    from omnicrawler.fetching.page_probe import fetch_analysis_page

    result, rendered, error = fetch_analysis_page(url, force_browser=True, browser_reason=_analysis_browser_reason)
    if error:
        raise RuntimeError(error)
    comparable = rendered and _same_page_sample(result, url)
    return (decode_body(result) if rendered else ""), comparable


def main(task_settings: dict[str, Any] | None = None) -> None:
    import argparse
    import sys

    import yaml
    parser = argparse.ArgumentParser(description="智能爬虫 — 自动分析网页结构并生成配置")
    parser.add_argument("input", help="HTML 文件路径 或 URL")
    parser.add_argument("-o", "--output", help="输出 YAML 配置路径")
    parser.add_argument("--url", help="页面原始 URL（用于分页检测，当 input 为文件时提供）")
    parser.add_argument("--json", action="store_true", help="输出完整分析 JSON 而非 YAML")
    parser.add_argument(
        "--always-browser",
        action="store_true",
        help="即使静态 HTML 已足以生成配置，也强制运行期用浏览器抓取（逃生阀）",
    )
    parser.add_argument(
        "--item-path",
        help="显式指定 JSON 记录路径（如 $.results[*]），跳过自动打分；只对 JSON 载荷生效",
    )
    args = parser.parse_args()

    # 获取 HTML：URL 走共享安全分析栈；文件直接读
    initial_rendered = False
    comparable_input = bool(args.url)
    html: str
    url = args.url or ""
    item_path_override = str(getattr(args, "item_path", "") or "")
    if args.input.startswith("http://") or args.input.startswith("https://"):
        url = args.input
        try:
            from omnicrawler.extraction.extractors import decode_body
            from omnicrawler.fetching.page_probe import fetch_analysis_page

            result, initial_rendered, analysis_error = fetch_analysis_page(args.input, browser_reason=_analysis_browser_reason)
            if analysis_error:
                raise RuntimeError(analysis_error)
            if result.status >= 400:
                raise RuntimeError(f"页面获取失败：HTTP {result.status}")
            html = decode_body(result)
            comparable_input = _same_page_sample(result, url)
            url = result.final_url or url
        except Exception as exc:  # noqa: BLE001 —— 抓取失败必须以非零退出码暴露
            print(f"错误: 无法获取页面内容（{type(exc).__name__}: {exc}）", file=sys.stderr)
            raise SystemExit(2) from exc
        if not html.strip():
            print(
                f"错误: 抓到的页面内容为空（{url}；可能是 JS 动态渲染或反爬拦截）",
                file=sys.stderr,
            )
            raise SystemExit(2)
    else:
        html = Path(args.input).read_text(encoding="utf-8", errors="replace")

    if args.json:
        analysis = analyze_page(html, url)
        output = json.dumps({
            "url": analysis.url, "page_type": analysis.page_type,
            "confidence": analysis.confidence,
            "rendered": initial_rendered,
            "patterns_count": len(analysis.patterns),
            "fields": analysis.fields,
            "pagination": analysis.pagination,
        }, ensure_ascii=False, indent=2)
    else:
        # 静态 HTML 与浏览器渲染各分析一次，取"验证记录数更多"的那份配置。
        # 静态结果弱（无可用配置 / 最像列表的组 <3 项 / 落在 aside·nav·footer）
        # 时才额外付出渲染开销——SPA 与 JS 渲染站点（scrapeme.live 首页、
        # quotes.toscrape.com/js）静态 DOM 里根本没有业务列表。
        best_config: dict[str, Any] | None = None
        best_html = html
        best_records = -1
        # 2026-11-26: 质量排名（有意义字段数 > 填充齐全数 > 记录数），
        #   「记录更多」不再等于「结果更好」。
        best_rank: tuple[int, int, int] = (-1, -1, -1)
        #: 走查 R4.2：只保留**胜出那份**配置的提醒，避免静态/渲染两份候选各报一遍。
        chosen_advisories: list[str] = []

        # 走查 R3.1：`from_render` 决定生成配置的 `source.kind` —— 分析用哪份 HTML，
        # 运行就用哪种抓取方式（静态 HTML 够用 ⇒ static_html，不必启动浏览器）。
        force_browser = bool(getattr(args, "always_browser", False))
        chosen_from_render = False
        # 走查 R3.2：先把交互信号一次性检出（静态 HTML 上判即可），
        # 「内容随滚动追加」直接进配置，其余信号走告警。
        signals = _interaction_signals(html)
        scroll_rounds = max((_SCROLL_ROUNDS.get(name, 0) for name in signals), default=0)

        route_reason = ""

        def _consider(candidate_html: str, *, from_render: bool, same_page: bool = False) -> None:
            nonlocal route_reason
            nonlocal best_config, best_html, best_records, best_rank, chosen_from_render, chosen_advisories
            local_advisories: list[str] = []
            try:
                candidate = analyze_to_config(
                    candidate_html, url, rendered=from_render,
                    force_browser=force_browser, scroll_rounds=scroll_rounds,
                    item_path_override=item_path_override, advisories=local_advisories,
                )
            except AutoConfigUnverifiedError:
                return
            # ★ 2026-11-27：`analyze_to_config` 刚刚已经在这份 HTML 上试跑过一遍；
            #   直接复用它的报告，别把上千次 select_nodes 再做一次（实测 84 行页面 0.4 s）。
            #   判据在 `verified_report` 里：config 与 html 任一边不同就重算。
            report_candidate = (
                verified_report(candidate, candidate_html)
                or verify_config(candidate, candidate_html)
                or {}
            )
            records = int(report_candidate.get("records") or 0)
            # 2026-11-26: 胜出判据从「记录数更多」改成「**质量排名更高**」。
            #   实测 randomuser.me：静态 42 条（字段全是 内容_span）vs 渲染后少量但字段有意义。
            #   按记录数比，渲染结果永远赢不了 —— 而静态那份是纯噪声。
            rank = _result_quality_rank(candidate, report_candidate)
            prefer = rank > best_rank
            if comparable_input and same_page and best_config is not None and task_settings and not force_browser:
                current, alternate = (best_config, best_html), (candidate, candidate_html)
                first, second = (alternate, current) if prefer else (current, alternate)
                route_reason = _requested_route_reason(*first, *second, task_settings, url)
                if route_reason:
                    prefer = not prefer
            if prefer:
                best_config, best_html, best_records = candidate, candidate_html, records
                best_rank = rank
                chosen_from_render = from_render
                chosen_advisories = local_advisories

        _consider(html, from_render=initial_rendered)
        static_analysis = analyze_page(html, url)
        static_top = static_analysis.patterns[0] if static_analysis.patterns else None
        # ★ 2026-11-26：`js_pagination` 也要让静态结果算「弱」。
        #   判据：页面留着一个**空的分页挂载点**（`<div id="static-pagination"></div>`），
        #   说明页码是 JS 拉回来填的 —— 静态 HTML 里只有首屏那几条。
        #   实测 webscraper.io/.../ajax：每页 3 条共 3 页，静态只拿到 3 条却报「足够」。
        weak = (
            best_config is None
            or static_top is None
            or static_top.count < 3
            or _is_chrome_path(static_top.css_path)
            or "js_pagination" in signals
            # 2026-11-26：静态结果「像不像业务数据」也进判据。
            #   零个有意义字段（全是 内容_<tag> 兜底名）⇒ 静态 DOM 里没有业务结构，
            #   必须再试一次渲染；否则用户拿到一列列 内容_span 还以为成功了。
            or not _meaningful_field_names(best_config)
        )
        # ★ 2026-11-27：内嵌数据链路（extract.embedded_json）的字段名来自载荷键的
        #   中文映射，不会出现「内容_」兜底名；而且这类页面**本来就没有 DOM 列表**
        #   （static_top 必然为 None）。不特殊处理的话，一个 SSR 页会被判成
        #   "静态结果弱"，白跑一次浏览器渲染（实测多花 10s 以上），
        #   而渲染结果并不比内嵌数据更全。
        if _has_embedded_records(best_config):
            weak = False
        rendered_html = ""
        if weak and url and not initial_rendered:
            rendered, same_page = _fetch_rendered(url)
            if rendered.strip():
                rendered_html = rendered
                _consider(rendered, from_render=True, same_page=same_page)
                if chosen_from_render and not route_reason:
                    print(
                        "提示: 静态 HTML 的结构不足以生成可用配置，已改用浏览器渲染结果",
                        file=sys.stderr,
                    )

        if best_config is None:
            print("错误: 自动分析未能产出可用配置", file=sys.stderr)
            for line in _explain_no_config(
                html, static_top=static_top, rendered=rendered_html, signals=signals
            ):
                print(f"  · {line}", file=sys.stderr)
            raise SystemExit(3)
        config, html = best_config, best_html
        # 2026-11-26：给一句**结论**（这站属于哪类、要不要动手）。
        #   原来成功只打印条数与字段名，用户得自己反推「这是静态还是渲染」。
        _verdict, _why = _result_verdict(
            config=config,
            records=best_records,
            signals=signals,
            used_render=chosen_from_render,
        )
        if route_reason:
            _verdict = "选用渲染样本" if chosen_from_render else "选用静态样本"
            _why = route_reason
        _verdict_line = f"结论: {_verdict}" + (f" —— {_why}" if _why else "")
        # ★ 2026-11-27：把结论**写进配置文件本身**，不只是打到 stderr。
        #   实测 docs.python.org：stdout 里那份 YAML 看起来完全正常（有 source / crawl /
        #   extract），用户 `-o cfg.yaml` 之后就把 stderr 的「未找到业务列表」丢掉了，
        #   于是一份**取到的全是兜底列名**的配置被当成可用配置带走。
        #   注释不改变 YAML 语义，但会跟着文件走。
        _verdict_header = (
            f"# 自动分析结论: {_verdict}"
            + (f" —— {_why}" if _why else "")
            + "\n"
        )
        if task_settings is not None:
            try:
                apply_task_goal(config, task_settings)
                _check_verified(config, html)
            except (ValueError, AutoConfigUnverifiedError) as exc:
                # B-P2-2：自动配置验证失败（RuntimeError 子类）与参数错误统一转
                # 友好 SystemExit(3)，不再以 Python traceback 退出。
                print(f"错误: {exc}", file=sys.stderr)
                raise SystemExit(3) from exc
        # 走查 R3.1：让用户知道运行期会用哪种抓取方式（这直接决定耗时可否省下浏览器）。
        chosen_kind = str((config.get("source") or {}).get("kind") or "")
        if chosen_kind in {"static_html", "crawl"} and not chosen_from_render:
            print(
                f"提示: 静态 HTML 已足以生成配置，运行期按 {chosen_kind} 抓取（不启动浏览器）；"
                "如判定失手，加 --always-browser 可强制走浏览器",
                file=sys.stderr,
            )
        # 2026-11-26：字段名被相似度替换过时**必须说出来**。
        #   静默改用户的话等于撒谎 —— 用户以为抓「卡片标题」，实际抓「正文」。
        substitutions = ((config.get("task") or {}).get("field_substitutions") or {})
        if isinstance(substitutions, dict) and substitutions:
            pairs = "；".join(f"{user} → {real}" for user, real in substitutions.items())
            print(f"提示: 以下字段名页面上没有完全对应的，已按最接近的取：{pairs}", file=sys.stderr)
        # 走查 R3.2：交互信号必须**说出来** —— 要么已自动配好（滚动），要么告知要手工补录。
        for line in _interaction_advice(
            () if route_reason else signals,
            scroll_rounds=scroll_rounds,
            iframe_locators=_iframe_locators(html),
            embedded_ok=_has_embedded_records(config),
        ):
            print(f"提示: {line}", file=sys.stderr)
        # 走查 R4.2：记录路径拿不太准（单对象 / 候选接近）、或有嵌套没展开时，如实说出来。
        for line in chosen_advisories:
            print(f"提示: {line}", file=sys.stderr)
        output = _verdict_header + yaml.dump(
            config, allow_unicode=True, default_flow_style=False, sort_keys=False
        )
        try:
            report = verified_report(config, html) or verify_config(config, html)
        except AutoConfigUnverifiedError as exc:
            # B-P2-2：最终验证失败同样转友好 SystemExit(3)，不抛 traceback。
            print(f"错误: {exc}", file=sys.stderr)
            raise SystemExit(3) from exc
        print(
            f"已验证: {report['records']} 条记录 / {report['items']} 个列表项"
            f" / 字段 {report['fields']}",
            file=sys.stderr,
        )
        # 2026-11-26：一句话结论 —— 用户问的就是「这站能不能抓」，
        #   而不是「多少条记录」。放在最后一行，紧挨着结果。
        print(_verdict_line, file=sys.stderr)

    if args.output:
        Path(args.output).write_text(output, encoding="utf-8")
        print(f"已写入: {args.output}")
    else:
        print(output)


if __name__ == "__main__":
    main()
