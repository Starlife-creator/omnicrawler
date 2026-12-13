"""N1：场景基因增强 — 提取后缺失字段用基因池最优选择器补提 + 反馈进化。

设计（收益最大化 / 风险最小化）：
- 默认关闭：无 ``scene`` 或 ``scene.sqlite3`` 不存在 → 零行为、零开销。
- 字段级去重：一页内每个缺失字段只补一次（``MAX_AUGMENT_FIELDS_PER_PAGE`` 硬上限），
  满足「基因进化只需要样本反馈」，避免 100 条记录 × N 字段的查询风暴。
- 只补提第一个缺失该字段的记录，不做跨记录值复用（列表页同字段值可能不同，复用会填错）。
- HTML 列表只在原行片段中补提；归属不明确时不试。标量候选有多值时保持缺项。
- 整文档单节点 → str / 多节点 → list；空 → 视为未命中不写回。
- 全程 try/except，任何失败仅告警，绝不阻断主流程（提取/保存/导出）。

选择器类型：css / xpath 沿用本模块原有的 lxml 抽取（保留「多节点 → list」
的既有语义）；regex / jsonpath / text 转交 ``doc_extractors``，不自建抽取
逻辑。理由是 doc_extractors 已经把这三种类型实现好了，且各自带上了本模块
不需要重造的东西：

- ``regex`` 走 ``_regex_value`` → ``safe_regex_search``，带病态正则防护
- ``jsonpath`` 走 ``core.jsonpath`` 引擎（作用于页内 JSON-LD）
- 返回的 ``SlotHit`` 带 ``confidence`` 与 ``evidence``

此前本模块用 ``lxml.cssselect`` 统一分派，仅特判 xpath，regex/jsonpath 落到
cssselect() 必抛 SelectorSyntaxError 并被吞成 None，再被记为 miss ——
而 ``scenes/annual_report.yaml`` 的 4 个基因全是 regex，即出厂场景 100%
命中该缺陷路径，持续往适应度统计写入假 miss。

不在支持类型内的基因跳过且**不写反馈**，否则每轮都会记一个必然失败的 miss，
把好基因持续压低。计数见 ``skipped_unsupported_type``。
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from .quality import _field_missing

LOGGER = logging.getLogger(__name__)

MAX_AUGMENT_FIELDS_PER_PAGE = 30

_LXML_SELECTOR_TYPES = frozenset({"css", "xpath"})
# 转交 doc_extractors 的类型（与 HTMLDocExtractor / TextDocExtractor
# 实际处理的 extractor_type 对齐；jsonpath 作用于页内 JSON-LD）
_DELEGATED_SELECTOR_TYPES = frozenset({"regex", "jsonpath", "text"})
_SUPPORTED_SELECTOR_TYPES = _LXML_SELECTOR_TYPES | _DELEGATED_SELECTOR_TYPES


def gene_augment_html(
    result: Any,
    records: list[Any],
    fields: dict[str, Any],
    scene: str,
    db_path: str | Path,
    *, item_selector: str = "",
) -> dict[str, Any]:
    """对缺失字段做基因补提并反馈，返回统计；任何异常静默降级。

    Args:
        result: FetchResult（含原始 HTML）。
        records: ExtractedRecord 列表（带 .data 字典）。
        fields: extract.fields 配置（name -> rule dict）。
        scene: 场景 ID（GenePool.recommend/record 的场景键）。
        db_path: scene.sqlite3 路径。
        item_selector: 原生 HTML 列表的行选择器；不能确定行归属时不补提。

    Returns:
        ``{"active", "augmented", "hit", "miss", "skipped_no_gene",
        "skipped_unsupported_type", "skipped_no_document"}`` 统计。
    """
    stats = {
        "active": False,
        "augmented": 0,
        "hit": 0,
        "miss": 0,
        "skipped_no_gene": 0,
        "skipped_unsupported_type": 0,
        "skipped_no_document": 0,
    }
    if not scene or not fields or not records:
        return stats
    db = Path(db_path)
    if not db.exists():
        return stats
    try:
        from lxml import html as lxml_html  # 可选依赖：仅 css/xpath 需要
    except Exception:  # noqa: BLE001
        lxml_html = None
    try:
        from ..extraction.extractors import decode_body
    except Exception:  # noqa: BLE001
        return stats
    stats["active"] = True

    # 1. 收集缺失字段（字段级去重；只记录第一个缺失该字段的 record 作补提样本）
    missing: dict[str, Any] = {}
    for record in records:
        data = getattr(record, "data", None) or {}
        evidence = getattr(record, "evidence", {})
        if not isinstance(data, dict) or not isinstance(evidence, dict) or evidence.get("_review"):
            continue
        for name, rule in fields.items():
            if not isinstance(rule, dict) or name in missing:
                continue
            if item_selector:
                trace = evidence.get(name)
                if (record.record_type != "html_item" or name in data
                        or not _confirmed_gap(trace, result.final_url)):
                    continue
            if _field_missing(data, str(name), rule):
                missing[name] = record
                if len(missing) >= MAX_AUGMENT_FIELDS_PER_PAGE:
                    break
        if len(missing) >= MAX_AUGMENT_FIELDS_PER_PAGE:
            break
    if not missing:
        return stats

    try:
        from ..state.scene_store import SceneStore
        from .gene_pool import GenePool

        html_text = decode_body(result)
        groups = _scoped_groups(html_text, item_selector, records, missing, result.final_url)
        if not groups:
            return stats
        with SceneStore(db) as store:
            pool = GenePool(store)
            for item, fragment, targets in groups:
                document = lxml_html.fromstring(fragment) if lxml_html is not None else None
                _augment_group(pool, stats, scene, fields, targets, item, fragment, document)
    except Exception:  # noqa: BLE001 — 补提错误不阻断原始提取，不输出页面或选择器内容
        LOGGER.warning("场景补提未完成，保留未补齐的字段")
    return stats


def _confirmed_gap(trace: Any, url: str) -> bool:
    """Only a real miss can be supplemented, not an existing blank or a failed rule."""
    if not isinstance(trace, dict) or trace.get("source_url") != url:
        return False
    if trace.get("candidate") is not None or trace.get("error") or trace.get("conflicts"):
        return False
    if trace.get("clean_value") is not None or trace.get("raw_value") is not None:
        return False
    if "matches" in trace and (type(trace["matches"]) is not int or trace["matches"] != 0):
        return False
    attempts = trace.get("attempts", [trace])
    return (isinstance(attempts, list) and bool(attempts)
            and all(isinstance(step, dict) and type(step.get("matches")) is int and step["matches"] == 0
                    and step.get("source_url", url) == url and not step.get("error") and not step.get("conflicts")
                    and step.get("clean_value") is None and step.get("raw_value") is None
                    for step in attempts))


def _scoped_groups(
    text: str, selector: str, records: list[Any], missing: dict[str, Any], url: str,
) -> list[tuple[int | None, str, dict[str, Any]]]:
    """Use the original HTML processor's ordinal and tree; never guess by output order."""
    if not selector:
        return [(None, text, missing)]
    from ..extraction.html_tools import node_markup, parse_html_shared, select_nodes

    nodes = select_nodes(parse_html_shared(text), selector)
    rows = [r for r in records if r.record_type == "html_item"]
    if len(nodes) != len(rows):
        return []
    identities = {id(node) for node in nodes}
    grouped: dict[int, dict[str, Any]] = {}
    for name, record in missing.items():
        grouped.setdefault(id(record), {})[name] = record

    result: list[tuple[int | None, str, dict[str, Any]]] = []
    for ordinal, (node, row) in enumerate(zip(nodes, rows, strict=True), 1):
        index = row.evidence.get("item")
        if type(index) is not int or index != ordinal or row.source_url != url:
            return []
        # Nested matches are not disjoint item scopes. Do not count them as misses.
        parent = node.parent
        while parent is not None:
            if id(parent) in identities:
                return []
            parent = parent.parent
        selected = grouped.get(id(row))
        if selected:
            result.append((ordinal, node_markup(node), selected))
    return result


def _augment_group(
    pool: Any, stats: dict[str, Any], scene: str, fields: dict[str, Any], missing: dict[str, Any],
    item: int | None, html_text: str, document: Any,
) -> None:
    """One isolated fragment per selected row, still one recommendation per field per page."""
    from ..services.text_extraction import HTMLDocExtractor, TextDocExtractor
    from ..state.scene_store import SlotDefinition

    lxml_targets: dict[str, Any] = {}
    html_defs: list[Any] = []
    text_defs: list[Any] = []
    targets: dict[str, Any] = {}
    for field, record in missing.items():
        # min_trials=0：让 YAML 播种的冷启动基因也参与补提，
        # 否则 0 尝试基因被过滤，闭环永远无法启动（无反馈可积累）
        genes = pool.recommend(scene, field, limit=1, min_trials=0)
        if not genes:
            stats["skipped_no_gene"] += 1
            continue
        gene = genes[0]
        if gene.selector_type not in _SUPPORTED_SELECTOR_TYPES:
            # 不支持的类型：跳过，且不写反馈——否则每轮都会记一个
            # 必然失败的 miss，把好基因持续压低。
            stats["skipped_unsupported_type"] += 1
            continue
        if item is not None:
            # Do not reinterpret page-absolute XPath or compound alternatives as relative.
            if gene.selector_type == "xpath" and (not gene.selector.strip().startswith("./") or "|" in gene.selector):
                continue
            # Text-only fallback cannot satisfy attribute/transformation contracts.
            rule = fields[field]
            if (any(rule.get(k) for k in ("attr", "regex", "count_selector", "transforms", "value_map"))
                    or rule.get("join") is not None
                    or any(not isinstance(candidate, str) for candidate in (rule.get("selectors") or []))):
                continue
        if gene.selector_type in _LXML_SELECTOR_TYPES:
            if document is None:
                stats["skipped_no_document"] += 1
                continue
            lxml_targets[field] = (record, gene)
            continue
        targets[field] = (record, gene)
        definition = SlotDefinition(
            scene=scene,
            slot_key=field,
            extractor_type=gene.selector_type,
            pattern=gene.selector,
        )
        (text_defs if gene.selector_type == "text" else html_defs).append(definition)

    # 转交类：一次解析、一次分派，避免逐字段重复建树
    hits: dict[str, Any] = {}
    ambiguous: set[str] = set()
    for extractor, definitions in (
        (HTMLDocExtractor(), html_defs),
        (TextDocExtractor(), text_defs),
    ):
        for slot_hit in extractor.extract(html_text, definitions):
            if item is not None and (slot_hit.evidence.get("error") or slot_hit.evidence.get("matches", 1) > 1):
                ambiguous.add(slot_hit.slot_key)
            elif slot_hit.value not in (None, "", []):
                hits[slot_hit.slot_key] = slot_hit.value
    for field, (record, gene) in targets.items():
        if field in ambiguous:
            continue
        _apply(pool, stats, scene, field, record, gene, hits.get(field), item=item, rule=fields[field])

    # css/xpath：沿用本模块原有语义（多节点 → list）
    for field, (record, gene) in lxml_targets.items():
        value = _extract_with_selector(document, gene.selector, gene.selector_type)
        _apply(pool, stats, scene, field, record, gene, value, item=item, rule=fields[field])


def _apply(
    pool: Any,
    stats: dict[str, Any],
    scene: str,
    field: str,
    record: Any,
    gene: Any,
    value: Any,
    *,
    item: int | None,
    rule: dict[str, Any],
) -> None:
    """把一次补提结果写回记录并记反馈，命中/未命中共用。"""
    if value in (None, "", []):
        pool.record(scene, field, gene.selector, hit=False)
        stats["miss"] += 1
        return
    data = getattr(record, "data", None)
    if not isinstance(data, dict) or not _field_missing(data, field, rule):
        return
    if item is not None:
        if isinstance(value, list) and not rule.get("all"):
            return
        if rule.get("all") and not isinstance(value, list):
            value = [value]
        record.evidence[field] = {
            "source_url": record.source_url, "clean_value": value,
            "matches": len(value) if isinstance(value, list) else 1,
            "previous_attempt": record.evidence[field],
            "scene_augmentation": {"item": item, "selector_type": gene.selector_type,
                                   "selector_sha256": hashlib.sha256(gene.selector.encode("utf8")).hexdigest()},
        }
    data[field] = value
    pool.record(scene, field, gene.selector, hit=True)
    stats["hit"] += 1
    stats["augmented"] += 1


def _extract_with_selector(document: Any, selector: str, selector_type: str) -> Any:
    """在已解析 HTML 上按基因选择器提取；单节点→str，多节点→list，空→None。

    仅服务 css/xpath 基因；regex/jsonpath/text 由 doc_extractors 负责。
    """
    if not selector or document is None:
        return None
    try:
        if selector_type == "xpath":
            nodes = document.xpath(selector)
        else:
            nodes = document.cssselect(selector)
    except Exception:  # noqa: BLE001
        return None
    if not nodes:
        return None
    values: list[str] = []
    for node in nodes:
        text = " ".join(str(node.text_content() or "").split())
        if text:
            values.append(text)
    if not values:
        return None
    return values[0] if len(values) == 1 else values


__all__ = ["MAX_AUGMENT_FIELDS_PER_PAGE", "gene_augment_html"]
