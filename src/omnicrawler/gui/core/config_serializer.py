"""配置序列化模块。

实现 CrawlConfig ↔ YAML 的双向转换，支持版本标记和健壮的错误处理。
"""

from __future__ import annotations

import copy
import hashlib
import os
import re
from datetime import datetime
from io import StringIO
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import ruamel.yaml
from ruamel.yaml.comments import CommentedMap

from ..._version import __version__ as GUI_VERSION  # noqa: N812
from ...core.config_defaults import DEFAULTS
from ...core.field_value_source import ATTR_KEY, position_of
from ...core.secrets_store import SecretsStore
from ...core.utils import atomic_write_text, user_agent
from ..i18n import _
from .config_model import CrawlConfig, DownloadConfig, FieldDef


def _seal_ai_provider_keys(providers: dict) -> None:
    """S2.2.2：明文 API key 密封进 secrets_store，替换为 secret:// 引用。

    已是引用（secret:// 前缀）原样保留；密封失败（无 keyring 且无主密码）
    抛可读 ValueError，绝不回退写明文。
    """
    store = SecretsStore()
    for name, provider in providers.items():
        if not isinstance(provider, dict):
            continue
        key = provider.get("api_key")
        if not key or str(key).startswith("secret://"):
            continue
        try:
            store.set(f"ai.{name}.api_key", str(key))
        except Exception as exc:  # noqa: BLE001 - 统一包装为可读错误
            raise ValueError(_(f"无法安全保存 API key（{name}）: {exc}")) from exc
        provider["api_key"] = f"secret://ai.{name}.api_key"


def _create_yaml_handler() -> ruamel.yaml.YAML:
    """创建配置好的 ruamel.yaml 处理器。"""
    yaml = ruamel.yaml.YAML(typ="rt")
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.allow_unicode = True
    return yaml


def to_yaml(config: CrawlConfig, *, include_generated_header: bool = True) -> str:
    """将 CrawlConfig 序列化为 YAML 字符串。

    Args:
        config: 爬虫配置对象。

    Returns:
        格式化的 YAML 字符串，顶部包含版本标记注释。
    """
    yaml_handler = _create_yaml_handler()

    # B-2：序列化前清理 seed 变更后的孤儿覆盖键（避免 YAML 残留无意义映射）
    config.prune_orphan_overrides()

    # 构建嵌套字典
    root = CommentedMap()

    # project
    project = CommentedMap()
    project["name"] = config.project_name
    project["task_id"] = config.task_id
    project["workspace"] = config.workspace
    project["intent"] = config.task_intent
    description = config.task_description.strip()
    original = _saved_description(config)
    if description:
        # Preserve existing trimming, but do not migrate an untouched legacy task.
        if "description" in _passthrough_section(config, "project") or description != original.strip():
            project["description"] = description
    elif original and config.task_description != original:
        # Omission would restore the old project value or expose task.description.
        project["description"] = ""
    root["project"] = project

    # source
    source = CommentedMap()
    source["kind"] = "feed" if config.source_kind == "rss" else config.source_kind
    source["seeds"] = config.seed_urls
    if config.per_url_template_overrides:
        source["seed_template_overrides"] = CommentedMap(config.per_url_template_overrides)
    if config.pagination:
        source["pagination"] = config.pagination
    root["source"] = source

    # crawl
    crawl = CommentedMap()
    crawl["max_pages"] = config.max_pages
    crawl["concurrency"] = config.concurrency
    # ★ 安全边界必须写进去：不写就埋没在 passthrough 里，
    #   用户在界面上改不了，读回来也看不出当前值。
    crawl["same_host"] = config.same_host
    root["crawl"] = crawl

    # http
    http = CommentedMap()
    http["user_agent"] = config.user_agent
    http["respect_robots"] = config.respect_robots
    http["delay_seconds"] = config.delay
    # 未被 GUI 建模的键（B 类透传）必须让 passthrough 原值胜出——
    # `_deep_overlay` 让 root 胜出，写死默认值会静默覆盖用户配置（同 extract 段说明）。
    http["auto_browser_fallback"] = _passthrough_section(config, "http").get(
        "auto_browser_fallback", True
    )
    root["http"] = http

    # extract
    # GUI 目前只能编辑 fields（A 类）；mode / item_selector 属 B 类透传字段。
    # 旧实现把它们写死为 "html" / ""，而 _deep_overlay 让 root 胜出 ⇒
    # **在 GUI 里打开一个可用的配置并运行，会被静默降级**：
    #   item_selector 变空 → 整页当成一条记录（列表任务失效）；
    #   mode 变 html    → JSON API 任务不再走 JSON 抽取。
    # 这里改为「passthrough 有值就用原值，否则用默认值」。
    extract = CommentedMap()
    extract["mode"] = config.extract_mode()
    extract["item_selector"] = str(_passthrough_section(config, "extract").get("item_selector") or "")
    fields_map = CommentedMap()
    for f in config.fields:
        field_value = CommentedMap()
        # 空选择器不落盘：JSON 模式的规则用 path/paths，GUI 模型里 selector 恒空，
        # 若照样输出会往合法规则里塞一个无意义的 selector: ""。
        if f.selector:
            if config.extract_mode() == "json":
                # JSON 字段的契约键是 `path`（`json_field_values` 只认 `path` / `paths`），
                # 不是 `selector`。用户在表单"选择器"列里填的是 JSONPath —— 按模式翻译，
                # 而不是把 jsonpath 塞进 selector（那样运行时取不到值）。
                field_value["path"] = f.selector
            else:
                field_value["selector"] = f.selector
        if f.fallback_xpath:
            field_value["selectors"] = [
                {"selector": f.selector},
                {"xpath": f.fallback_xpath},
            ]
        if f.selector_type != "css":
            field_value["type"] = f.selector_type
        if f.attribute:
            field_value["attr"] = f.attribute
        if f.regex:
            field_value["regex"] = f.regex
        if f.required:
            field_value["required"] = True
        if f.all_values:
            field_value["all"] = True
        if f.freshness_seconds is not None:
            field_value["freshness_seconds"] = f.freshness_seconds
        fields_map[f.name] = field_value
    extract["fields"] = fields_map
    root["extract"] = extract

    # download
    download = CommentedMap()
    download["enabled"] = config.download.enabled
    if config.download.enabled:
        download["extensions"] = config.download.extensions
        download["output_dir"] = config.download.output_dir
    root["download"] = download

    topic = CommentedMap()
    topic["enabled"] = bool(config.topic_include_any or config.topic_include_all or config.topic_exclude)
    topic["include_any"] = config.topic_include_any
    topic["include_all"] = config.topic_include_all
    topic["exclude"] = config.topic_exclude
    topic["match_on"] = ["url", "anchor", "title", "heading", "text"]
    topic["keep_uncertain"] = config.keep_uncertain_topics
    topic["filter_records"] = True
    root["selection"] = CommentedMap({"topic": topic})

    pdf_backend = config.pdf_ocr
    saved_pdf = _passthrough_section(config, "processors").get("pdf")
    # A valid confirmed PDF uses the UI's "never" selection, but core YAML
    # expresses that selection as skip_ocr: true and ocr_backend: none.
    # Do not normalize a previously invalid confirmed declaration into a valid one.
    if (
        pdf_backend == "never"
        and isinstance(saved_pdf, dict)
        and saved_pdf.get("require_confirmed_generation") is True
        and saved_pdf.get("skip_ocr") is True
        and str(saved_pdf.get("ocr_backend", "none")).lower() == "none"
        and not saved_pdf.get("ocr_component")
    ):
        pdf_backend = "none"
    root["processors"] = CommentedMap({
        "pdf": CommentedMap({
            "enabled": config.process_pdf,
            "config": "builtin:pdf/generic_template.yaml",
            "skip_ocr": config.pdf_ocr == "never",
            # 条目 2：auto 必须原样写出。旧实现把 auto 折叠成 none，等于
            # 「自动」= 「没有 OCR」——扫描页会被静默跳过。auto 由 pdfx 运行期解析。
            "ocr_backend": pdf_backend,
        })
    })

    saved_updates = _passthrough_section(config, "updates")
    if saved_updates and bool(saved_updates.get("enabled", False)) == config.monitor_same_url:
        # The GUI checkbox models only updates.enabled. Do not rewrite independent
        # advanced switches (revisit_completed/detect_same_url_changes/keep_versions)
        # when the checkbox was not edited: they change what a saved task fetches.
        root["updates"] = CommentedMap(copy.deepcopy(saved_updates))
    else:
        root["updates"] = CommentedMap({
            "enabled": config.monitor_same_url,
            "revisit_completed": config.monitor_same_url,
            "detect_same_url_changes": bool(saved_updates.get("detect_same_url_changes", True)),
            "keep_versions": bool(saved_updates.get("keep_versions", True)),
        })

    # incremental (仅在启用时写入)
    if config.incremental:
        incremental = CommentedMap()
        incremental["skip_unchanged"] = True
        if config.since_date:
            incremental["since_date"] = config.since_date
        root["incremental"] = incremental

    # outputs
    outputs = CommentedMap()
    for name in ("jsonl", "csv", "xlsx", "parquet", "duckdb"):
        outputs[name] = name in config.output_formats
    root["outputs"] = outputs

    providers = CommentedMap()
    if config.ai_mode != "disabled" and config.ai_provider:
        provider = CommentedMap({
            "type": "openai_compatible",
            "base_url": config.ai_base_url,
            "model": config.ai_model,
        })
        if config.ai_api_key_ref:
            provider["api_key"] = config.ai_api_key_ref
        providers[config.ai_provider] = provider
    # S2.2.2：AI api_key 出口加密——明文密封进 secrets_store，YAML 只写 secret:// 引用
    _seal_ai_provider_keys(providers)
    root["ai"] = CommentedMap({
        "mode": config.ai_mode,
        "default_provider": config.ai_provider,
        "providers": providers,
        "routing": CommentedMap(),
        "fallback": ["deterministic"],
        "extraction": CommentedMap({
            "mode": config.extraction_mode,
            "prompt": config.ai_extraction_prompt or "",
            "chunk_strategy": config.ai_chunk_strategy,
            "max_tokens_per_chunk": config.ai_max_tokens_per_chunk,
        }),
    })

    resources = CommentedMap()
    resources["profile"] = config.resource_profile
    root["resources"] = resources

    if config.passthrough:
        _omit_implicit_file_defaults(config, root)
        root = CommentedMap(_deep_overlay(copy.deepcopy(config.passthrough), root))
        _sync_seed_overrides(config, root["source"])

    # 序列化
    stream = StringIO()
    yaml_handler.dump(root, stream)
    yaml_str = stream.getvalue()

    # 添加头部注释
    if not include_generated_header:
        return yaml_str
    header = (
        f"# OmniCrawler GUI v{GUI_VERSION} - "
        + _(f"生成于 {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
        + f"# task_id: {config.task_id}\n"
    )
    return header + yaml_str


def from_yaml(yaml_str: str) -> CrawlConfig:
    """从 YAML 字符串反序列化为 CrawlConfig。

    Args:
        yaml_str: YAML 格式的配置字符串。

    Returns:
        CrawlConfig 实例。

    Raises:
        ValueError: YAML 格式错误或必填字段缺失时抛出。
    """
    yaml_handler = _create_yaml_handler()

    # 移除外层可能的 BOM
    yaml_str = yaml_str.lstrip("\ufeff")

    try:
        raw = yaml_handler.load(yaml_str)
    except Exception as e:
        raise ValueError(_(f"YAML 解析失败: {e}")) from e

    if raw is None:
        raise ValueError(_("YAML 内容为空"))

    if not isinstance(raw, dict):
        raise ValueError(_("YAML 顶层必须是映射 (mapping)"))

    config = CrawlConfig()
    config.passthrough = copy.deepcopy(dict(raw))

    # ---- project ----
    project = raw.get("project", {})
    if isinstance(project, dict):
        config.project_name = str(project.get("name", config.project_name))
        if isinstance(project.get("task_id"), str) and project["task_id"].strip():
            config.task_id = project["task_id"].strip()
        config.workspace = str(project.get("workspace", config.workspace))
        config.task_intent = str(project.get("intent", config.task_intent))
    config.task_description = _saved_description(config)

    # ---- source ----
    source = raw.get("source", {})
    if isinstance(source, dict):
        kind = source.get("kind", "static_html")
        if isinstance(kind, str):
            config.source_kind = ("feed" if kind == "rss" else kind)
        seeds = source.get("seeds", [])
        if isinstance(seeds, list):
            config.seed_urls = [str(s) for s in seeds if s is not None]
        # B-2 闸门：逐 URL 模板强制覆盖
        overrides = source.get("seed_template_overrides")
        if isinstance(overrides, dict):
            config.per_url_template_overrides = {
                str(k): str(v) for k, v in overrides.items() if v is not None
            }
        pagination = source.get("pagination")
        if isinstance(pagination, dict):
            config.pagination = dict(pagination)

    # ---- crawl ----
    crawl = raw.get("crawl", {})
    if isinstance(crawl, dict):
        config.max_pages = int(crawl.get("max_pages", config.max_pages))
        config.delay = float(crawl.get("delay_seconds", config.delay))
        config.concurrency = int(crawl.get("concurrency", config.concurrency))
        config.same_host = bool(crawl.get("same_host", config.same_host))
        pagination = crawl.get("pagination")
        if isinstance(pagination, dict) and config.pagination is None:
            legacy = dict(pagination)
            if "param" in legacy and "parameter" not in legacy:
                legacy["parameter"] = legacy.pop("param")
            legacy.setdefault("type", "page")
            config.pagination = legacy

    # ---- http ----
    http = raw.get("http", {})
    if isinstance(http, dict):
        config.user_agent = str(http.get("user_agent", config.user_agent))
        config.respect_robots = bool(http.get("respect_robots", config.respect_robots))
        config.delay = float(http.get("delay_seconds", config.delay))

    # ---- extract ----
    extract = raw.get("extract", {})
    fields_list: list[FieldDef] = []
    if isinstance(extract, dict):
        fields = extract.get("fields", {})
        if isinstance(fields, dict):
            for field_name, field_spec in fields.items():
                if isinstance(field_spec, dict):
                    selector = str(field_spec.get("selector", ""))
                    selector_type = str(field_spec.get("type", "css"))
                    if selector_type not in ("css", "xpath", "jsonpath"):
                        selector_type = "css"
                    attr = field_spec.get("attr")
                    regex = field_spec.get("regex")
                    fallback_xpath = ""
                    selector_candidates = field_spec.get("selectors", [])
                    if isinstance(selector_candidates, list):
                        for candidate in selector_candidates:
                            if isinstance(candidate, dict) and candidate.get("xpath"):
                                fallback_xpath = str(candidate["xpath"])
                                break
                    fields_list.append(FieldDef(
                        name=str(field_name),
                        selector=selector,
                        selector_type=selector_type,  # type: ignore[arg-type]
                        attribute=str(attr) if attr else None,
                        regex=str(regex) if regex else None,
                        required=bool(field_spec.get("required", False)),
                        all_values=bool(field_spec.get("all", False)),
                        fallback_xpath=fallback_xpath or None,
                        freshness_seconds=(
                            field_spec.get("freshness_seconds")
                            if type(field_spec.get("freshness_seconds")) is int else None
                        ),
                        # 从配置加载时**显式**落定取值位置（按既有形状推导，契约见
                        # core/field_value_source.py）⇒ 旧配置零迁移，且"表单行未选位置"
                        # 与"配置本来就写着空选择器"不再混为一谈（后者是合法的取元素自身）。
                        position=position_of(
                            {"selector": selector, ATTR_KEY: attr if attr else ""}
                        ).key,
                    ))
    config.fields = fields_list

    selection = raw.get("selection", {})
    topic = selection.get("topic", {}) if isinstance(selection, dict) else {}
    if isinstance(topic, dict):
        config.topic_include_any = [str(item) for item in topic.get("include_any", [])]
        config.topic_include_all = [str(item) for item in topic.get("include_all", [])]
        config.topic_exclude = [str(item) for item in topic.get("exclude", [])]
        config.keep_uncertain_topics = bool(topic.get("keep_uncertain", True))

    # ---- download ----
    download = raw.get("download", {})
    if isinstance(download, dict):
        enabled = bool(download.get("enabled", False))
        # ★ 2026-12-03：缺省/异常时回到 `DEFAULTS`，不地雷写一份。
        #   此前写死 `[".pdf", ".jpg"]`，与 CLI 默认（含 doc/docx/xls/xlsx/csv/zip）不一致。
        extensions = download.get("extensions", [])
        if isinstance(extensions, list) and extensions:
            ext_list = [str(e) for e in extensions]
        else:
            ext_list = list(DEFAULTS["download"]["extensions"])
        output_dir = str(download.get("output_dir", "downloads"))
        config.download = DownloadConfig(
            enabled=enabled,
            extensions=ext_list,
            output_dir=output_dir,
        )

    # ---- incremental ----
    incremental = raw.get("incremental", {})
    if isinstance(incremental, dict):
        config.incremental = bool(incremental.get("skip_unchanged", False))
        since = incremental.get("since_date")
        if since:
            config.since_date = str(since)

    processors = raw.get("processors", {})
    pdf = processors.get("pdf", {}) if isinstance(processors, dict) else {}
    if isinstance(pdf, dict):
        config.process_pdf = bool(pdf.get("enabled", False))
        backend = str(pdf.get("ocr_backend", "none")).casefold()
        # 条目 2：auto 与 none 语义不同，必须原样保留。
        # 旧实现把非 paddle/tesseract 一律当 auto，导致显式 none（用户主动关闭）
        # 在往返后变成「自动」，反而可能开启 OCR。
        config.pdf_ocr = (
            "never" if pdf.get("skip_ocr", False)
            else backend if backend in {"paddle", "tesseract", "none", "auto"}
            else "auto"
        )

    updates = raw.get("updates", {})
    if isinstance(updates, dict):
        config.monitor_same_url = bool(updates.get("enabled", False))

    outputs = raw.get("outputs", {})
    if isinstance(outputs, dict):
        selected = [name for name in ("jsonl", "csv", "xlsx", "parquet", "duckdb") if outputs.get(name, False)]
        if selected:
            config.output_formats = selected

    ai = raw.get("ai", {})
    if isinstance(ai, dict):
        config.ai_mode = str(ai.get("mode", "disabled"))
        config.ai_provider = str(ai.get("default_provider", ""))
        providers = ai.get("providers", {})
        provider = providers.get(config.ai_provider, {}) if isinstance(providers, dict) else {}
        if isinstance(provider, dict):
            config.ai_base_url = str(provider.get("base_url", ""))
            config.ai_model = str(provider.get("model", ""))
            config.ai_api_key_ref = str(provider.get("api_key", ""))
        extraction = ai.get("extraction", {})
        if isinstance(extraction, dict):
            mode = str(extraction.get("mode", "selector")).casefold()
            if mode in ("selector", "ai", "hybrid"):
                config.extraction_mode = mode  # type: ignore[assignment]
            config.ai_extraction_prompt = str(extraction.get("prompt") or "") or None
            config.ai_chunk_strategy = str(extraction.get("chunk_strategy", "auto"))
            try:
                config.ai_max_tokens_per_chunk = int(extraction.get("max_tokens_per_chunk", 4000))
            except (TypeError, ValueError):
                pass

    resources = raw.get("resources", {})
    if isinstance(resources, dict):
        profile = str(resources.get("profile", "balanced")).casefold()
        if profile in ("economy", "balanced", "performance"):
            config.resource_profile = profile  # type: ignore[assignment]

    # ---- 尝试从注释中提取 task_id ----
    match = re.search(r"^\s*#\s*task_id:\s*([a-f0-9-]+)\s*$", yaml_str, re.MULTILINE)
    explicit_id = isinstance(project, dict) and isinstance(project.get("task_id"), str) and project["task_id"].strip()
    if match and not explicit_id:
        config.task_id = match.group(1)

    return config


def verify_yaml_version(filepath: Path, expected_sha256: str) -> None:
    if not filepath.is_file() or hashlib.sha256(filepath.read_bytes()).hexdigest() != expected_sha256:
        raise ValueError(_("任务文件已在外部更改，请重新打开核对，或另存当前草稿。"))


def save_yaml(config: CrawlConfig, filepath: Path, *, expected_sha256: str | None = None) -> str:
    """将配置保存为 YAML 文件。

    Args:
        config: 爬虫配置对象。
        filepath: 目标文件路径。
    """
    filepath.parent.mkdir(parents=True, exist_ok=True)
    yaml_str = to_yaml(config)
    if expected_sha256 is not None:
        verify_yaml_version(filepath, expected_sha256)
    atomic_write_text(filepath, yaml_str)
    return hashlib.sha256(yaml_str.encode("utf-8")).hexdigest()


def load_yaml(filepath: Path) -> CrawlConfig:
    return load_yaml_versioned(filepath)[0]


def load_yaml_versioned(filepath: Path) -> tuple[CrawlConfig, str]:
    """从 YAML 文件加载配置。

    Args:
        filepath: YAML 文件路径。

    Returns:
        CrawlConfig 实例。

    Raises:
        FileNotFoundError: 文件不存在时抛出。
        ValueError: 文件格式或内容无效时抛出。
    """
    if not filepath.is_file():
        raise FileNotFoundError(_(f"配置文件不存在: {filepath}"))
    try:
        original = filepath.read_bytes()
        yaml_str = original.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(_(f"文件编码错误，请使用 UTF-8 编码: {e}")) from e
    config = from_yaml(yaml_str)
    project = config.passthrough.get("project", {})
    explicit_id = isinstance(project, dict) and isinstance(project.get("task_id"), str) and project["task_id"].strip()
    comment_id = re.search(r"^\s*#\s*task_id:\s*([a-f0-9-]+)\s*$", yaml_str, re.MULTILINE)
    if not explicit_id and not comment_id:
        # Legacy files have no persisted identity. Reopening the same canonical
        # path must retain its new baseline; never infer an older task's identity.
        canonical = os.path.normcase(str(filepath.resolve()))
        config.task_id = str(uuid5(NAMESPACE_URL, "omnicrawler:legacy-config:" + canonical))
        if not isinstance(project, dict):
            project = {}
        project["identity_origin"] = "legacy_config_path"
        config.passthrough["project"] = project
    return config, hashlib.sha256(original).hexdigest()


def format_yaml(yaml_str: str) -> str:
    """格式化 YAML 字符串（保留注释）。

    Args:
        yaml_str: 原始 YAML 字符串。

    Returns:
        格式化后的 YAML 字符串。
    """
    yaml_handler = _create_yaml_handler()
    try:
        data = yaml_handler.load(yaml_str)
    except Exception:
        return yaml_str
    stream = StringIO()
    yaml_handler.dump(data, stream)
    return stream.getvalue()


def _omit_implicit_file_defaults(config: CrawlConfig, root: dict) -> None:
    """Do not change an existing task's plan or trial just by saving.

    Only omit defaults added by the GUI overlay. The original YAML stays
    authoritative for explicit settings. A config loaded from any source (file,
    seeds, API, template) already has non-empty passthrough; a freshly created
    GUI config does not, so its defaults are still written explicitly. Saving a
    loaded config must not change its plan hash or what it fetches.
    """
    project = _passthrough_section(config, "project")
    if "intent" not in project and config.task_intent == CrawlConfig.task_intent:
        root["project"].pop("intent", None)
    if "user_agent" not in _passthrough_section(config, "http") and config.user_agent == user_agent("GUI"):
        root["http"].pop("user_agent", None)
    original = _passthrough_section(config, "ai").get("extraction", {})
    if not isinstance(original, dict):
        original = {}
    ai_root = root.get("ai")
    if not isinstance(ai_root, dict) or not isinstance(ai_root.get("extraction"), dict):
        return
    extraction = ai_root["extraction"]
    defaults = {"mode": CrawlConfig.extraction_mode, "prompt": "",
                "chunk_strategy": CrawlConfig.ai_chunk_strategy,
                "max_tokens_per_chunk": CrawlConfig.ai_max_tokens_per_chunk}
    for key, default in defaults.items():
        if key not in original and extraction.get(key) == default:
            del extraction[key]
    if not extraction:
        del ai_root["extraction"]


def _sync_seed_overrides(config: CrawlConfig, source: dict) -> None:
    """Keep explicit clears out of the overlay without editing unrelated keys."""
    original = _passthrough_section(config, "source")
    bindings = original.get("seed_template_overrides")
    seeds = original.get("seeds")
    if not isinstance(bindings, dict):
        return
    # A newly added seed can activate a previously dormant binding. Entries
    # outside both sets were never edited by the form and must survive.
    managed = set(config.seed_urls)
    if isinstance(seeds, list):
        managed.update(url for url in seeds if isinstance(url, str))
    # Other source keys can alias this same YAML map. Detach before editing.
    saved = copy.copy(source["seed_template_overrides"])
    for url in managed.intersection(bindings):
        previous = bindings[url]
        current = config.per_url_template_overrides.get(url)
        if current is None and isinstance(previous, str):
            saved.pop(url, None)
        elif not isinstance(previous, str) and current == str(previous):
            # An opaque value projected as display text is not a template edit.
            saved[url] = copy.deepcopy(previous)
    if saved != source["seed_template_overrides"]:
        source["seed_template_overrides"] = saved


def _saved_description(config: CrawlConfig) -> str:
    """Match TaskIR's project-first precedence, including explicit blanks."""
    project = _passthrough_section(config, "project")
    task = _passthrough_section(config, "task")
    value = project.get("description", task.get("description"))
    return str(value) if value is not None else ""


def _passthrough_section(config: CrawlConfig, name: str) -> dict:
    """取出 passthrough 中某个顶层段（非映射或缺失时返回空字典）。

    B 类字段（GUI 不编辑、但 AppConfig 需要）在往返时必须原样保留——
    见 tests/unit/config/test_gui_config_preservation.py 的契约。
    """
    section = config.passthrough.get(name)
    return section if isinstance(section, dict) else {}

def _deep_overlay(base: Any, overlay: Any) -> Any:
    if isinstance(base, dict) and isinstance(overlay, dict):
        result = copy.deepcopy(base)
        for key, value in overlay.items():
            result[key] = _deep_overlay(result[key], value) if key in result else copy.deepcopy(value)
        return result
    return copy.deepcopy(overlay)
