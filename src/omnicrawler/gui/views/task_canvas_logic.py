"""TaskCanvas 纯逻辑缝（FINAL 长期债 #1 Phase C——Strangler 第一刀）。

从 task_canvas.py 抽出的与 Qt 无关的纯函数，作为后续渐进置换的接缝：
- field_fingerprint：试跑一致性校验的字段集指纹（PRD §2.2.3）
- selector_kind：XPath/CSS 判定（与 step3_fields.selector_kind 同语义）
- intent_from_text：一句话描述 → 意图推断（本地启发式回退）

另含少量与 Qt 无关的共享常量（SOURCE_KIND_SHORT：采集方式简写，草稿摘要用）。

UI 结构性拆分（五区子控件）待视觉回归基线建立后再行推进。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from typing import Any, Literal

from ..core.config_model import CrawlConfig, FieldDef
from ..i18n import _

# 采集方式简写（草稿摘要用）
SOURCE_KIND_SHORT = {
    "static_html": _("静态网页"),
    "crawl": _("栏目发现"),
    "browser": _("动态浏览器"),
    "rest": _("REST API"),
    "feed": _("RSS/Feed"),
    "focused": _("定向采集"),
}

OUTPUT_FORMATS = [
    ("jsonl", _("JSONL")),
    ("csv", _("CSV")),
    ("xlsx", _("Excel")),
]

TRIAL_PAGES_DEFAULT = 3
TRIAL_PAGES_MIN = 1
TRIAL_PAGES_MAX = 10

# P1：本地启发式补全的通用字段规则（无 AI 轨的兜底来源，绝不覆盖用户字段）
GENERIC_FIELD_RULES: tuple[FieldDef, ...] = (
    FieldDef(name=_("标题"), selector="h1", selector_type="css"),
    FieldDef(name=_("链接"), selector="a", selector_type="css"),
    FieldDef(name=_("日期"), selector="time", selector_type="css"),
    FieldDef(name=_("作者"), selector=".author", selector_type="css"),
    FieldDef(name=_("摘要"), selector=".description", selector_type="css"),
)


def field_fingerprint(fields: Iterable[FieldDef]) -> str:
    """字段指纹：字段名 + 选择器 + 类型的有序序列化 MD5。

    刻意只序列化 name/selector/selector_type 三元组——顺序无关的展示性
    属性（required/help 等）变更不应使试跑指纹失效。
    """
    parts = [
        f"{f.name}\x1f{f.selector}\x1f{f.selector_type}" for f in fields
    ]
    # usedforsecurity=False：这是**试跑指纹的短键**，不是安全摘要。不标就会在拒绝
    # 非安全摘要的 FIPS 类环境里直接 raise，而这个函数只是用来判「字段集变了没有」。
    return hashlib.md5("\n".join(parts).encode("utf-8"), usedforsecurity=False).hexdigest()


def crawl_fingerprint(config: CrawlConfig) -> str:
    """生成会影响采集/提取结果的稳定指纹，排除名称、调度和交付设置。"""
    passthrough_keys = (
        "source", "crawl", "http", "browser", "pagination", "extract", "processors",
    )
    goal = config.passthrough.get("task", {})
    payload = {
        "goal": {key: goal[key] for key in ("requested_fields", "multi_value_fields", "unsupported")
                 if isinstance(goal, dict) and key in goal},
        "seed_urls": config.seed_urls,
        "source_kind": config.source_kind,
        # Live form values can differ from the saved passthrough during a trial.
        "same_host": config.same_host,
        "seed_template_overrides": {
            url: config.per_url_template_overrides[url]
            for url in config.seed_urls if url in config.per_url_template_overrides
        },
        "max_pages": config.max_pages,
        "delay": config.delay,
        "concurrency": config.concurrency,
        "resource_profile": config.resource_profile,
        "pagination": config.pagination,
        "fields": [
            {
                "name": field.name,
                "selector": field.selector,
                "selector_type": field.selector_type,
                "attribute": field.attribute,
                "regex": field.regex,
                "required": field.required,
                "all_values": field.all_values,
                "fallback_xpath": field.fallback_xpath,
            }
            for field in config.fields
        ],
        "download": {
            "enabled": config.download.enabled,
            "extensions": config.download.extensions,
        },
        "process_pdf": config.process_pdf,
        "pdf_ocr": config.pdf_ocr,
        "snapshot_mode": config.snapshot_mode,
        "extraction_mode": config.extraction_mode,
        "ai_extraction_prompt": config.ai_extraction_prompt,
        "ai_chunk_strategy": config.ai_chunk_strategy,
        "ai_max_tokens_per_chunk": config.ai_max_tokens_per_chunk,
        "respect_robots": config.respect_robots,
        "topics": {
            "any": config.topic_include_any,
            "all": config.topic_include_all,
            "exclude": config.topic_exclude,
            "keep_uncertain": config.keep_uncertain_topics,
        },
        "advanced": {
            key: config.passthrough[key]
            for key in passthrough_keys
            if key in config.passthrough
        },
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def checked_trial_fields(coverage: Any) -> tuple[int, list[dict[str, Any]]]:
    """Use only the counts derived from retained rows, never the preview or pre-dedup totals."""
    if not isinstance(coverage, dict):
        return 0, []
    total, rows = coverage.get("records"), coverage.get("fields")
    if type(total) is not int or total <= 0 or not isinstance(rows, list):
        return 0, []
    keys = ("valid", "missing", "present", "unassessed", "nulls")
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("name"), str)
                or type(row.get("required")) is not bool or type(row.get("requested")) is not bool
                or any(type(row.get(key)) is not int or not 0 <= row[key] <= total for key in keys)
                or row["present"] + row["missing"] != total or row["valid"] > row["present"]
                or row["nulls"] > row["present"] or row["valid"] + row["unassessed"] > total):
            return 0, []
    return total, rows


def optional_field_question(
    config: CrawlConfig, details: dict[str, Any], *, strategy: Literal["risk", "divergence"] = "risk",
) -> tuple[str, int, int] | None:
    """Ask about one mixed optional column. Rank by affected sample rows, then by exact name."""
    if strategy not in {"risk", "divergence"}:
        raise ValueError("未知的选填字段提问策略")
    run_id = details.get("run_id")
    if (details.get("accepted") is not True or details.get("status") != "succeeded"
            or details.get("decision") != "matched" or not isinstance(run_id, str)
            or not re.fullmatch("[0-9a-f]{32}", run_id)):
        return None
    total, rows = checked_trial_fields(details.get("field_coverage"))
    if type(details.get("records")) is not int or total != details["records"] or total < 2:
        return None
    counts = Counter(field.name for field in config.fields)
    optional = {field.name for field in config.fields if field.required is False and counts[field.name] == 1}
    labels = Counter(row["name"] for row in rows)
    choices = [
        (row["name"], total, row["missing"]) for row in rows
        if row["name"] in optional and labels[row["name"]] == 1 and re.fullmatch(r"[\w .-]{1,80}", row["name"])
        and not row["required"] and not row["unassessed"] and not row["nulls"]
        and 0 < row["valid"] == row["present"] < total
    ]
    if strategy == "divergence":
        def divergence_key(item: tuple[str, int, int]) -> tuple[float, int, str]:
            name, total, missing = item
            p = missing / total
            entropy = -(p * math.log2(p) + (1 - p) * math.log2(1 - p))
            return (-round(entropy * missing, 12), -missing, name)
        return min(choices, key=divergence_key, default=None)
    return min(choices, key=lambda item: (-item[2], item[0]), default=None)


def trial_result_is_current(ok: bool, captured: str | None, current: str) -> bool:
    """Legacy direct callers bind at completion; asynchronous callers pass input identity."""
    return ok and (captured is None or captured == current)


def apply_optional_field_answer(config: CrawlConfig, name: str, *, required: bool) -> bool:
    """Write one answer about an optional field into the editable draft.

    The answer is useful feedback only when it changes a unique optional field to
    required. Keeping optional, cancelling, or answering a missing/duplicate field
    must not silently rewrite the draft. Return whether the draft changed."""
    matches = [field for field in config.fields if field.name == name]
    if len(matches) != 1 or matches[0].required is True or required is not True:
        return False
    config.fields = [replace(field, required=True) if field.name == name else field
                     for field in config.fields]
    return True


def selector_kind(selector: str) -> Literal["css", "xpath"]:
    """判断选择器是 XPath 还是 CSS（默认 css）；与 step3_fields.selector_kind 同语义。"""
    stripped = (selector or "").strip()
    if not stripped:
        return "css"
    # XPath 通常以 / .// ( @ [ 或 // 开头；CSS 选择器不会
    if stripped.startswith(("/", ".//", "(", "@", "//")) or "[@" in stripped:
        return "xpath"
    return "css"


def intent_from_text(text: str) -> str:
    """从一句话描述推断意图（与 natural_language_task 保持同语义的本地回退）。

    以下中文关键词是内部意图匹配词（非 UI 文案），刻意不翻译。
    """
    lowered = (text or "").lower()
    if any(word in lowered for word in ("下载", "附件", "pdf", "download")):  # noqa
        return "download_files"
    if any(word in lowered for word in ("监测", "变化", "定时", "监控")):  # noqa
        return "monitor_changes"
    if any(word in lowered for word in ("栏目", "列表", "整站", "采集整个")):  # noqa
        return "collect_section"
    return "save_page"
