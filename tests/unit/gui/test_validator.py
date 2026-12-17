"""GUI 配置校验器（validate_schema/validate_selector_format/validate_full_config）测试。

无 Qt 依赖：纯逻辑校验，可直接在 CI 跑。
"""

from __future__ import annotations

from omnicrawler.gui.core.config_model import CrawlConfig, FieldDef
from omnicrawler.gui.core.validator import (
    validate_full_config,
    validate_schema,
    validate_selector_format,
)


def _field(**overrides) -> FieldDef:
    base = {"name": "title", "selector": "h1.title"}
    base.update(overrides)
    return FieldDef(**base)


def _schema_dict(**overrides) -> dict:
    """构造一份默认合法的 Schema 字典。

    2026-09-24：validate_schema 的 REQUIRED_TOP_KEYS 强制已补生效，
    默认 dict 必须含全部必需段（crawl / http 无字段级检查，存在即可）。
    """
    base = {
        "project": {"name": "demo", "workspace": "work/demo"},
        "source": {"kind": "static_html", "seeds": ["https://example.com"]},
        "crawl": {"max_pages": 10},
        "http": {"delay_seconds": 1.0},
        "extract": {"fields": {"title": {"selector": "h1", "type": "css"}}},
    }
    base.update(overrides)
    return base


# ── validate_selector_format ─────────────────────────────────────


def test_valid_css_selector_passes() -> None:
    assert validate_selector_format(_field()) == []


def test_xpath_selector_flagged_when_type_is_css() -> None:
    errors = validate_selector_format(_field(selector="//div[@id='main']"))
    assert any("XPath" in e for e in errors)


def test_jsonpath_selector_flagged_when_type_is_css() -> None:
    errors = validate_selector_format(_field(selector="$.data.items[0].title"))
    assert any("JSONPath" in e for e in errors)


def test_css_selector_flagged_when_type_is_xpath() -> None:
    errors = validate_selector_format(_field(selector=".content", selector_type="xpath"))
    assert any("XPath" in e for e in errors)


def test_jsonpath_bare_key_is_accepted() -> None:
    """裸 key 与引擎一致放行（2026-12-11 订正）。

    此前断言「必须以 $ 开头」，但引擎 `json_path()` 与配置校验都接受裸 key
    （`sources/site_adapters.py` 内部就写 `links.next.href`），GUI 要求 $ 会把
    能跑通的路径判成非法。判据现在统一交给 `compile_path`。
    """
    assert validate_selector_format(_field(selector="data.items", selector_type="jsonpath")) == []


def test_empty_selector_reported() -> None:
    errors = validate_selector_format(_field(selector="   "))
    assert any("选择器为空" in e for e in errors)


# ── validate_schema ──────────────────────────────────────────────


def test_valid_schema_no_errors_no_warnings() -> None:
    errors, warnings = validate_schema(_schema_dict())
    assert errors == []
    assert warnings == []


def test_unknown_top_key_reported() -> None:
    errors, _ = validate_schema(_schema_dict(unknown_section={}))
    assert any("未知的顶层配置项" in e for e in errors)


def test_missing_required_section_flagged() -> None:
    """2026-09-24：REQUIRED_TOP_KEYS 强制补生效的反向守卫。

    此前该常量定义但零调用点——缺必需段静默通过（「定义了却不生效」型缺陷）。
    """
    partial = {k: v for k, v in _schema_dict().items() if k in {"project", "source"}}
    errors, _ = validate_schema(partial)
    assert any("缺少必需的配置项" in e for e in errors)
    for key in ("crawl", "http", "extract"):
        assert any(key in e for e in errors if "缺少必需" in e), (key, errors)


def test_missing_project_name_reported() -> None:
    errors, _ = validate_schema(_schema_dict(project={"workspace": "w"}))
    assert any("project.name" in e for e in errors)


def test_missing_workspace_warns_only() -> None:
    _, warnings = validate_schema(_schema_dict(project={"name": "demo"}))
    assert any("workspace" in w for w in warnings)


def test_missing_source_kind_reported() -> None:
    errors, _ = validate_schema(_schema_dict(source={"seeds": ["https://example.com"]}))
    assert any("source.kind" in e for e in errors)


def test_unsupported_source_kind_reported() -> None:
    errors, _ = validate_schema(_schema_dict(source={"kind": "teleport", "seeds": []}))
    assert any("不支持的 source.kind" in e for e in errors)


def test_empty_seeds_reported_except_redis_scrapy() -> None:
    errors, _ = validate_schema(
        _schema_dict(source={"kind": "static_html", "seeds": []})
    )
    assert any("seeds" in e for e in errors)


def test_empty_seeds_allowed_for_redis() -> None:
    errors, _ = validate_schema(_schema_dict(source={"kind": "redis", "seeds": []}))
    assert errors == []


def test_extra_source_kinds_extend_whitelist() -> None:
    errors, _ = validate_schema(
        _schema_dict(source={"kind": "custom_plugin", "seeds": ["redis://srv"]}),
        extra_source_kinds={"custom_plugin"},
    )
    assert errors == []


def test_empty_extract_fields_warns_auto_extraction() -> None:
    _, warnings = validate_schema(_schema_dict(extract={"fields": {}}))
    assert any("自动提取" in w for w in warnings)


# ── validate_full_config ─────────────────────────────────────────


def _valid_config(**overrides) -> CrawlConfig:
    base = {"seed_urls": ["https://example.com"]}
    base.update(overrides)
    return CrawlConfig(**base)


def test_full_config_valid_passes() -> None:
    errors, _ = validate_full_config(_valid_config())
    assert errors == []


def test_full_config_invalid_source_kind_reported() -> None:
    errors, _ = validate_full_config(_valid_config(source_kind="not_a_kind"))
    assert any("网站类型" in e for e in errors)


def test_full_config_propagates_field_selector_errors() -> None:
    cfg = _valid_config(fields=[_field(selector="//div", selector_type="css")])
    errors, _ = validate_full_config(cfg)
    assert any("XPath" in e for e in errors)


def test_full_config_placeholder_warns() -> None:
    cfg = _valid_config(seed_urls=["https://{{domain}}.example.com"])
    _, warnings = validate_full_config(cfg)
    assert any("占位符" in w for w in warnings)


# ── 取值位置（W2.2）：空选择器在"取元素自身"位置下合法 ──────────────────


def test_element_positions_allow_empty_selector() -> None:
    from omnicrawler.core.field_value_source import POSITION_ELEMENT, POSITION_ELEMENT_ATTR

    assert validate_selector_format(_field(selector="", position=POSITION_ELEMENT)) == []
    assert (
        validate_selector_format(
            _field(selector="", attribute="href", position=POSITION_ELEMENT_ATTR)
        )
        == []
    )


def test_element_attr_without_attribute_is_reported() -> None:
    from omnicrawler.core.field_value_source import POSITION_ELEMENT_ATTR

    errors = validate_selector_format(_field(selector="", attribute="", position=POSITION_ELEMENT_ATTR))
    assert any("属性名" in issue for issue in errors), errors


def test_unset_position_with_empty_selector_is_reported() -> None:
    errors = validate_selector_format(_field(selector="", position=None))
    assert any("选择器为空" in issue for issue in errors), errors


def test_attribute_name_written_as_selector_is_reported() -> None:
    """反向检查：`selector: href` 会被引擎当 CSS 选择器找 ⇒ 静默取不到值，必须拦住。"""
    errors = validate_selector_format(_field(selector="href"))
    assert errors and "属性名" in errors[0], errors


def test_validate_schema_plugin_kind_without_seeds_is_allowed() -> None:
    """插件注册的动态源无需 seeds（入口常为输入文件，见 #75）。"""
    errors, _ = validate_schema(
        _schema_dict(source={"kind": "academic-paper-downloader", "file": "savedrecs.xls"}),
        extra_source_kinds={"academic-paper-downloader"},
    )
    assert not any("seeds" in e for e in errors)


def test_validate_schema_builtin_kind_still_requires_seeds() -> None:
    errors, _ = validate_schema(_schema_dict(source={"kind": "static_html", "seeds": []}))
    assert any("seeds" in e for e in errors)


def test_validate_full_config_plugin_kind_without_seeds() -> None:
    """GUI 完整校验对插件文件型源不再要求种子 URL。"""
    config = CrawlConfig(source_kind="academic-paper-downloader")
    errors, _ = validate_full_config(config, extra_source_kinds={"academic-paper-downloader"})
    assert not any("种子" in e or "seeds" in e for e in errors)



def test_file_source_validates_declared_files_instead_of_website_seeds() -> None:
    local = _valid_config(source_kind="file", seed_urls=[], passthrough={
        "source": {"kind": "file", "local_files": ["sample.geojson"]},
    })
    assert validate_full_config(local)[0] == []

    for source in ({"kind": "file"}, {"kind": "file", "local_files": None}):
        legacy = _valid_config(source_kind="file", passthrough={"source": source})
        assert validate_full_config(legacy)[0] == []
        legacy.seed_urls = []
        assert any("种子 URL" in error for error in validate_full_config(legacy)[0])

    for files in ([], "", [""], [False], ["sample.geojson", ""], ["sample.geojson"] * 1001):
        missing = _valid_config(source_kind="file", seed_urls=["https://example.invalid/"], passthrough={
            "source": {"kind": "file", "local_files": files},
        })
        assert any("source.local_files" in error for error in validate_full_config(missing)[0])

    for kind in ("static_html", "sse", "websocket"):
        missing = _valid_config(source_kind=kind, seed_urls=[], passthrough={
            "source": {"kind": kind, "local_files": ["sample.geojson"]},
        })
        assert any("种子 URL" in error for error in validate_full_config(missing)[0])
