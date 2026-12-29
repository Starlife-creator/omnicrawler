"""配置数据模型模块。

定义爬虫配置的核心数据结构：CrawlConfig, FieldDef, DownloadConfig。
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

if TYPE_CHECKING:
    from ...services.ux_service import QuickTaskDraft

from ...core.config_defaults import DEFAULTS
from ...core.field_value_source import (
    ATTR_KEY,
    POSITION_CHILD,
    POSITION_ELEMENT_ATTR,
    position_of,
)
from ...core.utils import localnow
from ...core.utils import user_agent as _user_agent
from ...templates.template_catalog import PLACEHOLDER_RE
from ..i18n import _


@dataclass
class FieldDef:
    """字段提取定义。"""

    name: str
    selector: str
    selector_type: Literal["css", "xpath", "jsonpath"] = "css"
    attribute: str | None = None  # 提取属性，如 'href'
    regex: str | None = None
    required: bool = False
    all_values: bool = False
    fallback_xpath: str | None = None
    #: 取值位置（`core/field_value_source.py` 契约）。``None`` ＝"表单里还没选"——
    #: 由表单控件填入；**从配置加载时由 `config_serializer` 按既有形状显式推导**，
    #: 因此旧配置零迁移，而"新加一行却忘填选择器"不会被静默当成另一种语义。
    position: str | None = None
    #: Optional per-field freshness limit in seconds, compiled onto this field projection node.
    freshness_seconds: int | None = None

    def resolved_position(self) -> str:
        """实际生效的取值位置：显式声明优先，否则按既有形状推导（契约）。"""
        if self.position:
            return str(self.position)
        return position_of({"selector": self.selector, ATTR_KEY: self.attribute}).key

    def validate(self, *, require_selector: bool = True) -> list[str]:
        """校验单个字段定义的合法性。

        ``require_selector=False`` 用于 JSON 抽取模式：该模式的字段契约是
        ``path`` / ``paths``（见 extraction.jsonpath.json_field_values），而 ``path``
        属 GUI 不建模的透传键 ⇒ 模型里的 ``selector`` 恒为空。若仍强制要求选择器，
        合法 JSON 配置将无法从 GUI 启动（实测报「字段 xx 的选择器不能为空」）。

        ★ 2026-09-15：选择器是否必填**改由取值位置契约判定**（`core/field_value_source.py`）——
        「取条目元素自身（文本/属性）」本来就允许选择器为空，引擎也支持；此前 GUI 单方面
        报「选择器不能为空」，导致「取本条记录自己的 href」这种规则在表单里建不出来。
        """
        errors: list[str] = []
        if not self.name or not self.name.strip():
            errors.append(_("字段名不能为空"))
        # 待判定的位置：**显式声明优先**；未声明时只有"选择器非空"才敢当成 child
        #（不能反过来推导成 element —— 那会把"忘填选择器"静默解释成另一种语义）。
        pending = self.position or (POSITION_CHILD if (self.selector or "").strip() else None)
        if require_selector:
            if pending is None:
                # 表单里新加的一行：位置未选、选择器也空 ⇒ 必须显式选择
                errors.append(
                    _(
                        f"字段 '{self.name}' 的选择器不能为空"
                        "（若要取条目元素自身，请先选择取值位置）"
                    )
                )
            elif pending == POSITION_CHILD and not (self.selector or "").strip():
                errors.append(_(f"字段 '{self.name}' 选择了「子元素」取值位置，但选择器为空"))
            elif pending == POSITION_ELEMENT_ATTR and not (self.attribute or "").strip():
                errors.append(_(f"字段 '{self.name}' 选择了「元素自身属性」，但属性名为空"))
        if self.selector_type not in ("css", "xpath", "jsonpath"):
            errors.append(_(f"字段 '{self.name}' 的选择器类型无效: {self.selector_type}"))
        if self.regex:
            try:
                re.compile(self.regex)
            except re.error as e:
                errors.append(_(f"字段 '{self.name}' 的正则表达式无效: {e}"))
        if self.freshness_seconds is not None and (
            type(self.freshness_seconds) is not int
            or not 1 <= self.freshness_seconds <= 10 * 366 * 24 * 3600
        ):
            errors.append(_(f"字段 '{self.name}' 的时效秒数须为 1 到 10 年的整数"))
        return errors


@dataclass
class DownloadConfig:
    """下载配置。"""

    enabled: bool = False
    # ★★ 2026-12-03（实测）：这里写死的 `[".pdf", ".jpg"]` 与 `DEFAULTS["download"]["extensions"]`
    #   （`.pdf/.doc/.docx/.xls/.xlsx/.csv/.zip`）**不一致**。后果不只是「默认值不同」：
    #
    #     GUI 里只勾「下载附件」不动扩展名 → 保存写出 `extensions: []`
    #     → `sources/sources.py` 的 `bool(extensions and ...)` 为 False
    #     → **一个附件都不下载**，而界面上写着「已启用」。
    #
    #   与 `DEFAULTS` 单点对齐（不地雷写一份）。
    extensions: list[str] = field(
        default_factory=lambda: list(DEFAULTS["download"]["extensions"])
    )
    output_dir: str = "downloads"

    def validate(self) -> list[str]:
        """校验下载配置。"""
        errors: list[str] = []
        if self.enabled:
            if not self.extensions:
                errors.append(_("下载已启用但未指定文件扩展名"))
            if not self.output_dir or not self.output_dir.strip():
                errors.append(_("下载已启用但未指定输出目录"))
        return errors


@dataclass
class CrawlConfig:
    """爬虫任务完整配置。"""

    # ---- 元数据 ----
    task_id: str = field(default_factory=lambda: str(uuid4()))
    project_name: str = field(default_factory=lambda: f"task_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
    workspace: str = ""
    # ★ 带偏移：不带的话，读取侧 `parse_iso_utc` 会把本地时间当成 UTC。
    created_at: str = field(default_factory=lambda: localnow())
    task_intent: str = "auto"
    task_description: str = ""

    # ---- 执行类型 ----
    runner_type: Literal["local", "remote"] = "local"

    # ---- 数据源 ----
    source_kind: str = "static_html"
    seed_urls: list[str] = field(default_factory=list)
    # B-2 闸门逐 URL 模板覆盖：URL → 强制模板 id（空串或 key 缺失 = 用 Categorizer 自动推荐）
    per_url_template_overrides: dict[str, str] = field(default_factory=dict)

    # ---- 爬取参数 ----
    # ★★ 2026-12-03（实测）：此前默认 10 / concurrency 2，而 `DEFAULTS["crawl"]` 是 100 / 4。
    #
    #   后果不是「界面显示不一样」—— `to_yaml` 会把这两个值**写进配置**：
    #
    #       GUI 里什么都不改，直接保存
    #       → YAML 里出现 crawl: {max_pages: 10, concurrency: 2}
    #       → CLI 跑起来只抓 10 页、并发 2
    #
    #   而用户**从未设过这两个值**。这是一种静默的行为降级。
    #
    #   与 `DEFAULTS` 单点对齐。注意 `setRange` 仍允许用户手改任意值。
    max_pages: int = DEFAULTS["crawl"]["max_pages"]
    #: 限制在入口域名内（`crawl.same_host`）。
    #:
    #: ★ 2026-12-03：本来它只存在于 `passthrough`（GUI 不建模），于是
    #:   「限制在同一站点」这个最基础的安全边界在界面上**根本没有入口**：
    #:   用户既看不到它当前是开还是关，也改不了。而 help_registry 里
    #:   已经把它写成「最基础的安全边界之一」。文案在说这件事，
    #:   界面却没有钩子 —— 那是承诺与实现的落差。
    same_host: bool = True
    delay: float = 1.0
    concurrency: int = DEFAULTS["crawl"]["concurrency"]
    resource_profile: Literal["economy", "balanced", "performance"] = "balanced"
    pagination: dict | None = None  # {"type": "page", "parameter": "page", "start": 1, "end": 10}

    # ---- 增量抓取 ----
    incremental: bool = False
    since_date: str | None = None  # "2026-01-01"

    # ---- 提取字段 ----
    fields: list[FieldDef] = field(default_factory=list)

    # ---- 下载 ----
    download: DownloadConfig = field(default_factory=DownloadConfig)

    # ---- 业务筛选、处理、更新与输出 ----
    topic_include_any: list[str] = field(default_factory=list)
    topic_include_all: list[str] = field(default_factory=list)
    topic_exclude: list[str] = field(default_factory=list)
    keep_uncertain_topics: bool = True
    process_pdf: bool = False
    #: PDF OCR 策略。``auto`` = 运行期按本机实际可用后端选择（不是"没有后端"）；
    #: ``never`` = 关闭；``none`` = 显式不启用后端（保留旧配置语义，往返不丢）；
    #: ``paddle`` / ``tesseract`` = 指定后端。
    pdf_ocr: str = "auto"
    monitor_same_url: bool = False
    output_formats: list[str] = field(default_factory=lambda: ["jsonl", "csv", "xlsx"])
    ai_mode: str = "disabled"
    ai_provider: str = ""
    ai_base_url: str = ""
    ai_model: str = ""
    ai_api_key_ref: str = ""

    # ---- 页面快照 ----
    snapshot_mode: bool = False  # 保存完整页面快照（单文件 HTML，含 CSS/图片）

    # ---- AI 智能提取 ----
    extraction_mode: Literal["selector", "ai", "hybrid"] = "selector"  # 选择器 / AI / 混合
    ai_extraction_prompt: str | None = None  # 自定义 AI 提取 prompt
    ai_chunk_strategy: str = "auto"  # auto | heading | fixed_chunk
    ai_max_tokens_per_chunk: int = 4000

    # ---- HTTP 选项 ----
    # A16：版本号不再硬编码，随包版本自动更新
    user_agent: str = field(default_factory=lambda: _user_agent("GUI"))
    respect_robots: bool = True

    # Raw template/config values that the five-step GUI does not edit. They are deep-merged
    # back on save so advanced pagination, plugins, sessions and processors are never lost.
    passthrough: dict[str, Any] = field(default_factory=dict, repr=False)

    def extract_mode(self) -> str:
        """有效抽取模式（html / json / auto …）。

        ``extract.mode`` 是 GUI 不建模的 B 类透传键，真值只存在于 passthrough；
        save_yaml 与校验器都必须走这个方法，避免两处各自解释「当前是什么模式」。
        """
        section = self.passthrough.get("extract")
        if isinstance(section, dict):
            return str(section.get("mode") or "html")
        return "html"

    def item_selector(self) -> str:
        """列表项容器选择器（``extract.item_selector``）——与 ``extract_mode`` 同为 B 类透传键。

        **GUI 自 2026-09-14 起可以编辑它**（此前只能保留）：没有它，从零在表单里
        建不出"列表"任务——整页会被当成**一条记录**。留空表示"非列表任务"。
        """
        section = self.passthrough.get("extract")
        if isinstance(section, dict):
            return str(section.get("item_selector") or "")
        return ""

    def set_extract_mode(self, value: str) -> None:
        """设置抽取模式（``extract.mode``，与 ``item_selector`` 同为 B 类透传键）。

        GUI 自 2026-09-14 起可编辑：**没有它就无法从表单创建 API 任务** ——
        只有 ``mode=json`` 才会走 JSON 字段契约（``path``），
        且校验器在 JSON 模式下跳过 CSS 选择器格式检查。
        """
        section = self._extract_passthrough()
        section["mode"] = (value or "html").strip() or "html"

    def item_path(self) -> str:
        """JSON 记录路径（``extract.item_path``，如 ``$.data[*]``）。"""
        section = self.passthrough.get("extract")
        return str(section.get("item_path") or "") if isinstance(section, dict) else ""

    def set_item_path(self, value: str) -> None:
        """写入 JSON 记录路径；**清空时移除该键**（避免给 HTML 任务留下无意义的空键）。"""
        section = self._extract_passthrough()
        text = (value or "").strip()
        if text:
            section["item_path"] = text
        else:
            section.pop("item_path", None)

    def _extract_passthrough(self) -> dict[str, Any]:
        """取（必要时创建）``passthrough['extract']``。B 类键都写在这里。"""
        section = self.passthrough.get("extract")
        if not isinstance(section, dict):
            section = {}
            self.passthrough["extract"] = section
        return section

    def set_item_selector(self, value: str) -> None:
        """写入列表项容器选择器（原地更新 ``passthrough['extract']``）。"""
        self._extract_passthrough()["item_selector"] = (value or "").strip()

    def set_draft_goal(self, draft: QuickTaskDraft, *, preserve_fields: bool = False) -> None:
        """Record requested outputs separately from the actual extraction rules."""
        goal = self.passthrough.setdefault("task", {})
        if draft.fields or not preserve_fields:
            goal.update(requested_fields=list(draft.fields), multi_value_fields=list(draft.multi_value_fields))
        goal.update(goal_warnings=list(draft.warnings), unsupported=list(draft.unsupported))
        dedup = getattr(draft, "deduplicate_by", ())
        if dedup:
            self._extract_passthrough()["deduplicate_by"] = list(dedup)

    def validate(self, *, require_seeds: bool = True) -> list[str]:
        """校验完整配置，返回错误列表，空列表表示校验通过。

        必须检查：
        - 至少一个种子 URL（``require_seeds=False`` 时豁免：插件文件型源无种子）
        - 字段可为空；为空时由内核自动提取标题、正文等通用内容
        - 所有选择器非空
        - max_pages > 0
        - 若增量模式开启，since_date 必须有值且格式合法
        - 所有字段名不能重复
        """
        errors: list[str] = []
        goal = self.passthrough.get("task", {})
        if isinstance(goal, dict):
            names = {field.name for field in self.fields}
            missing = [str(name) for name in goal.get("requested_fields", []) if name not in names]
            if missing:
                errors.append(_("需求字段尚未配置：") + "、".join(missing))
            multiple = goal.get("multi_value_fields") or []
            single = [f.name for f in self.fields if not f.all_values and f.name in multiple]
            if single:
                errors.append(_("需求要求保留全部取值，请检查多值字段：") + "、".join(single))
            if goal.get("unsupported"):
                errors.append(_("需求中仍有未支持的自动操作：") + "、".join(map(str, goal["unsupported"])))


        # 种子 URL
        valid_urls = [u for u in self.seed_urls if u and u.strip()]
        if require_seeds and not valid_urls:
            errors.append(_("至少需要一个种子 URL"))

        # 字段
        if self.fields:
            # JSON 模式的字段用 path/paths 定位，不适用「选择器必填」
            require_selector = self.extract_mode() != "json"
            field_names = []
            for f in self.fields:
                errors.extend(f.validate(require_selector=require_selector))
                field_names.append(f.name)
            if len(field_names) != len(set(field_names)):
                errors.append(_("字段名不能重复"))

        # max_pages
        if self.max_pages <= 0:
            errors.append(_("最大页数必须大于 0"))

        # 延迟
        if self.delay < 0:
            errors.append(_("请求延迟不能为负数"))

        # 并发
        if self.concurrency < 1:
            errors.append(_("并发数至少为 1"))
        if self.resource_profile not in ("economy", "balanced", "performance"):
            errors.append(_("资源模式必须是省电、均衡或全速"))
        if self.pdf_ocr not in ("auto", "never", "none", "paddle", "tesseract"):
            errors.append(_("PDF OCR 必须是自动、关闭、Paddle 或 Tesseract"))
        if self.ai_mode not in ("disabled", "local", "cloud", "custom"):
            errors.append(_("AI 模式无效"))
        if self.ai_mode != "disabled" and (not self.ai_base_url or not self.ai_model):
            errors.append(_("启用 AI 后需要填写 API 地址和模型名"))
        if not self.output_formats:
            errors.append(_("至少选择一种输出格式"))

        # 增量模式
        if self.incremental and self.since_date:
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", self.since_date):
                errors.append(_("起始日期格式无效，应为 YYYY-MM-DD"))

        # 下载配置
        errors.extend(self.download.validate())

        return errors

    def __post_init__(self) -> None:
        if not self.workspace:
            self.workspace = f"work/{self.project_name}"

    def is_valid(self) -> bool:
        """快速检查配置是否有效。"""
        return len(self.validate()) == 0

    def has_placeholders(self) -> bool:
        """检查是否存在未替换的模板占位符。

        B02-026：从「仅扫 seed_urls + fields[].selector」升级为整棵配置树扫描，
        覆盖 source.params / http.headers / source.login / pagination / max_pages /
        extract.item_selector / browser.actions[*].selector / topic_include_any 及
        passthrough 内嵌段等全部字符串值。占位符形态复用 template_catalog 的
        PLACEHOLDER_RE（`{{identifier}}`），与模板声明同源，避免注释性 `{{...}}` 误报。
        """
        def _scan(value: Any) -> bool:
            if isinstance(value, str):
                return bool(PLACEHOLDER_RE.search(value))
            if isinstance(value, dict):
                return any(_scan(item) for item in value.values())
            if isinstance(value, (list, tuple)):
                return any(_scan(item) for item in value)
            return False

        return _scan(asdict(self))

    def prune_orphan_overrides(self) -> int:
        """清理 seed_urls 变更后残留的 per_url_template_overrides 孤儿键。

        覆盖键以精确 URL 匹配种子；种子被删除/改名后旧键不再生效，
        序列化前清理可避免 YAML 中残留无意义映射。

        Returns:
            被清理的孤儿键数量。
        """
        if not self.per_url_template_overrides:
            return 0
        seeds = set(self.seed_urls)
        orphan = [url for url in self.per_url_template_overrides if url not in seeds]
        if not orphan:
            return 0
        for url in orphan:
            del self.per_url_template_overrides[url]
        return len(orphan)
