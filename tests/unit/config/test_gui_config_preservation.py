"""S3.3.2：配置往返 e2e + 结构化证据路径参数化测试。

本测试覆盖 B 类（passthrough 透传）字段的往返保活——即 GUI 不编辑
但 AppConfig 需要的字段（plugins、session、processors 等）在
CrawlConfig → YAML → CrawlConfig 往返后不丢失。

A 类（GUI 可编辑）字段的显式映射契约见 test_field_mapping_contract.py。
"""

from __future__ import annotations

import importlib.util

import pytest

pytestmark = pytest.mark.skipif(
    importlib.util.find_spec("ruamel") is None,
    reason="GUI YAML round-trip requires the optional ruamel.yaml dependency",
)


@pytest.mark.parametrize(
    ("project", "task", "expected"),
    [
        ({"description": "Project"}, {}, "Project"),
        ({}, {"description": "Legacy"}, "Legacy"),
        ({}, {"description": "  Legacy  "}, "  Legacy  "),
        ({"description": "Project"}, {"description": "Legacy"}, "Project"),
        ({"description": ""}, {"description": "Legacy"}, ""),
        ({"description": "  "}, {"description": "Legacy"}, "  "),
        ({}, {}, ""),
    ],
)
def test_description_edit_and_clear_follow_the_plan_without_rewriting_legacy_keys(
    project: dict, task: dict, expected: str,
) -> None:
    import json

    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml
    from omnicrawler.pipeline_ops.task_ir import TaskIR

    task = {**task, "requested_fields": ["sku", "amount"]}
    config = from_yaml(json.dumps({"project": project, "task": task}))
    assert config.task_description == expected
    unchanged = from_yaml(to_yaml(config)).passthrough
    assert ("description" in unchanged["project"]) == ("description" in project)
    assert unchanged["project"].get("description") == project.get("description")
    assert unchanged["task"] == task

    for edited in ("", "Changed", ""):
        config.task_description = edited
        config = from_yaml(to_yaml(config))
        assert config.task_description == edited
        assert config.passthrough["task"] == task
        assert TaskIR.from_config(config.passthrough).goal["description"] == edited


def test_description_save_keeps_existing_project_normalization_and_legacy_spacing() -> None:
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    config = from_yaml('project: {description: "  Current  "}\ntask: {description: "  Legacy  "}')
    saved = from_yaml(to_yaml(config)).passthrough
    assert saved["project"]["description"] == "Current"
    assert saved["task"]["description"] == "  Legacy  "


def test_gui_round_trip_preserves_advanced_template_sections() -> None:
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    original = """
template: {id: cms/example, version: 1.2.0}
project: {name: demo, workspace: work/demo, description: "采集政策附件"}
source:
  kind: site_wordpress
  seeds: [https://example.org/wp-json/wp/v2/posts]
  max_pages: 40
http:
  delay_seconds: 2
  headers: {Accept: application/json}
session: {persist_cookies: false, name: isolated}
plugins:
  paths: [plugins/site.py, plugins_installed/]
  fail_open: true
  enabled_market_plugins: [demo]
  permission_grants:
    demo:
      version: 1.0.0
      artifact_sha256: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
      creator: example-publisher
      permissions: [network]
processors: {pdf: {enabled: false, config: configs/pdf/generic_template.yaml}}
extract: {mode: json, fields: {}}
"""
    config = from_yaml(original)
    config.project_name = "edited"
    rendered = to_yaml(config)
    loaded = from_yaml(rendered)

    assert loaded.project_name == "edited"
    assert loaded.task_description == "采集政策附件"
    assert loaded.source_kind == "site_wordpress"
    assert loaded.passthrough["source"]["max_pages"] == 40
    assert loaded.passthrough["http"]["headers"]["Accept"] == "application/json"
    assert loaded.passthrough["session"]["name"] == "isolated"
    # 2026-09-13 补：本测试 fixture 原本就含 `extract: {mode: json, ...}`，
    # 却漏断言 mode —— 而 save_yaml 曾把它写死成 "html"，漏掉的正好是缺陷所在。
    assert loaded.passthrough["extract"]["mode"] == "json"
    assert loaded.passthrough["plugins"]["fail_open"] is True
    assert loaded.passthrough["plugins"]["paths"] == [
        "plugins/site.py",
        "plugins_installed/",
    ]
    assert loaded.passthrough["plugins"]["enabled_market_plugins"] == ["demo"]
    assert loaded.passthrough["plugins"]["permission_grants"]["demo"] == {
        "version": "1.0.0",
        "artifact_sha256": "a" * 64,
        "creator": "example-publisher",
        "permissions": ["network"],
    }


def test_prune_orphan_overrides_removes_stale_urls() -> None:
    """P2-5b：seed_urls 变更后，孤儿覆盖键被清理。"""
    from omnicrawler.gui.core.config_model import CrawlConfig

    config = CrawlConfig()
    config.seed_urls = ["https://a.example/list", "https://b.example/list"]
    config.per_url_template_overrides = {
        "https://a.example/list": "generic/html-table",
        "https://removed.example/list": "generic/list-detail",
        "https://renamed.example/list": "generic/single-page",
    }
    pruned = config.prune_orphan_overrides()
    assert pruned == 2
    assert config.per_url_template_overrides == {
        "https://a.example/list": "generic/html-table"
    }
    # 再次调用无孤儿，返回 0
    assert config.prune_orphan_overrides() == 0


def test_to_yaml_prunes_orphan_overrides_before_serialize() -> None:
    """P2-5b：序列化边界自动清理孤儿覆盖键（保存/运行前生效）。"""
    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.core.config_serializer import to_yaml

    config = CrawlConfig()
    config.seed_urls = ["https://a.example/list"]
    config.per_url_template_overrides = {
        "https://a.example/list": "generic/html-table",
        "https://stale.example/list": "generic/single-page",
    }
    yaml_str = to_yaml(config)
    assert "https://a.example/list" in yaml_str
    assert "https://stale.example/list" not in yaml_str
    assert config.per_url_template_overrides == {"https://a.example/list": "generic/html-table"}


@pytest.mark.parametrize("edit", ["one", "all", "remove_seed"])
def test_saving_an_edited_template_map_never_restores_removed_bindings(edit: str) -> None:
    import json

    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    first, second = "https://example.invalid/z", "https://example.invalid/a"
    original = {first: "tpl-z", second: "tpl-a"}
    source = {"seeds": [first, second], "seed_template_overrides": original, "future": {"flags": [0, False]}}
    cfg = from_yaml(json.dumps({"source": source}))
    if edit == "remove_seed":
        cfg.seed_urls.remove(first)
    elif edit == "all":
        cfg.per_url_template_overrides.clear()
    else:
        del cfg.per_url_template_overrides[first]
    saved = from_yaml(to_yaml(cfg))
    expected = {} if edit == "all" else {second: "tpl-a"}
    assert saved.per_url_template_overrides == expected
    assert saved.passthrough["source"]["seed_template_overrides"] == expected
    assert saved.passthrough["source"]["future"] == source["future"]
    assert cfg.passthrough["source"] == source


@pytest.mark.parametrize("prior", [["https://example.invalid/old"], [], None])
def test_clearing_a_new_seed_does_not_restore_its_dormant_template(prior: list[str] | None) -> None:
    import json

    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    added = "https://example.invalid/new"
    retained = {"https://example.invalid/other": "keep", "future": {"flag": False}}
    source: dict = {"seed_template_overrides": {added: "old-template", **retained}}
    if prior is not None:
        source["seeds"] = prior
    cfg = from_yaml(json.dumps({"source": source}))
    cfg.seed_urls.append(added)
    del cfg.per_url_template_overrides[added]
    saved = from_yaml(to_yaml(cfg)).passthrough["source"]
    assert saved["seeds"] == [*(prior or []), added]
    assert saved["seed_template_overrides"] == retained
    assert cfg.passthrough["source"] == source


def test_clearing_templates_leaves_an_unrelated_yaml_alias_intact() -> None:
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    cfg = from_yaml("""
source:
  seeds: [https://example.invalid/list]
  seed_template_overrides: &bindings
    https://example.invalid/list: keep-elsewhere
  future: *bindings
""")
    cfg.per_url_template_overrides.clear()
    saved = from_yaml(to_yaml(cfg)).passthrough["source"]
    assert saved["seed_template_overrides"] == {}
    assert saved["future"] == {"https://example.invalid/list": "keep-elsewhere"}


def test_template_save_preserves_absence_and_unmodelled_entries() -> None:
    import json

    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    assert "seed_template_overrides" not in from_yaml(to_yaml(from_yaml("source: {}"))).passthrough["source"]
    first, second = "https://example.invalid/z", "https://example.invalid/a"
    original = {first: {"future": [False, 0, "001"]}, second: "tpl-a", "other": "retained"}
    source = {"seeds": [first, second], "seed_template_overrides": original}
    cfg = from_yaml(json.dumps({"source": source}))
    cfg.per_url_template_overrides[second] = "replacement"
    saved = from_yaml(to_yaml(cfg)).passthrough["source"]["seed_template_overrides"]
    assert json.dumps(saved) == json.dumps({**original, second: "replacement"})
    assert cfg.passthrough["source"] == source


def test_gui_round_trip_keeps_unmodelled_extract_and_http_keys() -> None:
    """往返不得用硬编码默认值覆盖 B 类透传键。

    历史缺陷：`save_yaml` 把 `extract.mode` 写死 `"html"`、`extract.item_selector`
    写死 `""`、`http.auto_browser_fallback` 写死 `True`，而 `_deep_overlay` 让 root
    胜出 ⇒ **在 GUI 里打开一个可用的配置再运行，会被静默降级**：
    `item_selector` 变空（整页当成一条记录）、`mode` 变 html（JSON API 任务失效）。

    注意触发面：GUI 不是只在"另存为"时重写 YAML——`WorkerTaskRunner.start()`
    在把配置交给 worker 之前就调用 `save_yaml`，所以**每次运行都会发生**。
    """
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    original = """
project: {name: demo, workspace: work/demo}
source: {kind: static_html, seeds: [https://example.org/list]}
http: {auto_browser_fallback: false}
extract:
  mode: html
  item_selector: div.item
  fields: {title: {selector: h1}}
"""
    config = from_yaml(original)
    loaded = from_yaml(to_yaml(config))

    assert loaded.passthrough["extract"]["item_selector"] == "div.item"
    assert loaded.passthrough["extract"]["mode"] == "html"
    assert loaded.passthrough["http"]["auto_browser_fallback"] is False
    assert "title" in loaded.passthrough["extract"]["fields"]


def test_gui_round_trip_does_not_invent_auto_browser_fallback_when_absent() -> None:
    """配置未声明 auto_browser_fallback 时，默认仍按应用默认（True）输出。

    这一条锁定"只在 passthrough 有显式值时才让原值胜出"的语义：
    缺失 ≠ 被覆盖成 False。
    """
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    original = """
project: {name: demo, workspace: work/demo}
source: {kind: static_html, seeds: [https://example.org/list]}
extract: {mode: json, fields: {}}
"""
    loaded = from_yaml(to_yaml(from_yaml(original)))

    assert loaded.passthrough["http"]["auto_browser_fallback"] is True
    assert loaded.passthrough["extract"]["mode"] == "json"


def test_json_mode_fields_validate_and_keep_paths() -> None:
    """JSON 模式：GUI 不得用「选择器必填」卡住合法配置，也不得注入空 selector。

    历史缺陷：JSON 字段契约是 path / paths（见 extraction.jsonpath.json_field_values），
    而 GUI 模型只有 selector（未建模 path）⇒ 模型里 selector 恒空。两个后果：
    ① validate_full_config 直接拒绝，**合法 JSON 配置无法从 GUI 启动**；
    ② save_yaml 照样输出 selector 空串，往合法规则里塞无意义键。
    """
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml
    from omnicrawler.gui.core.validator import validate_full_config

    json_config = from_yaml(
        '''project: {name: api, workspace: work/api}
source: {kind: rest, seeds: [https://example.org/items]}
extract:
  mode: json
  item_path: $.items[*]
  fields:
    id: {path: id}
    value: {path: value}
'''
    )
    errors, _warnings = validate_full_config(json_config)
    assert not [e for e in errors if "选择器" in e], f"JSON 模式不应要求选择器：{errors}"

    loaded = from_yaml(to_yaml(json_config))
    fields = loaded.passthrough["extract"]["fields"]
    assert fields["id"]["path"] == "id"
    assert "selector" not in fields["id"], "不应往 JSON 字段规则里注入空 selector"

    # 反向护栏（2026-09-15 语义更新）：HTML 模式下"选择器为空"**不再是错误**——
    # 按取值位置契约（core/field_value_source.py）它就是「取条目元素自身文本」，引擎也支持。
    # 但**语义必须显式可见**：加载后该字段必须带上确定的位置，而不是含糊地放行。
    # （JSON 模式那条不许放松：见上面 `assert not [e for e in errors if "选择器" in e]`。
    #   而"表单里新加一行却忘填选择器"仍会报错 —— 由 `position is None` 分支守住。）
    from omnicrawler.core.field_value_source import POSITION_ELEMENT

    html_config = from_yaml(
        '''project: {name: h, workspace: work/h}
source: {kind: static_html, seeds: [https://example.org/]}
extract: {mode: html, fields: {title: {selector: ''}}}
'''
    )
    html_errors, _ = validate_full_config(html_config)
    assert not [e for e in html_errors if "选择器" in e], f"空选择器在「取元素自身」语义下合法：{html_errors}"
    loaded_html = from_yaml(to_yaml(html_config))
    assert loaded_html.fields[0].position == POSITION_ELEMENT, "位置必须显式落定，不许含糊放行"
def test_form_authored_json_field_is_written_as_path() -> None:
    """表单里那一列在 JSON 模式下装的是 JSONPath ⇒ 落盘必须写成 `path`。

    用户在表单里**没有**填 `path` 的地方（GUI 模型只有 selector）。若按 HTML 那样写
    `selector`，`json_field_values` 取不到值 —— 配置"看起来合法"、运行却是空字段。
    """
    from omnicrawler.gui.core.config_model import CrawlConfig, FieldDef
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    config = CrawlConfig()
    config.seed_urls = ["https://api.example/items"]
    config.source_kind = "rest"
    config.set_extract_mode("json")
    config.set_item_path("$.items[*]")
    config.fields = [FieldDef(name="id", selector="id"), FieldDef(name="value", selector="value")]

    loaded = from_yaml(to_yaml(config))
    extract = loaded.passthrough["extract"]
    assert extract["item_path"] == "$.items[*]"
    assert loaded.extract_mode() == "json"
    assert extract["fields"]["id"]["path"] == "id", extract["fields"]
    assert "selector" not in extract["fields"]["id"], "JSON 字段不许写成 selector"


def test_html_mode_field_still_written_as_selector() -> None:
    """反向护栏：HTML 模式仍写 `selector`，不能被 JSON 分支带偏。"""
    from omnicrawler.gui.core.config_model import CrawlConfig, FieldDef
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    config = CrawlConfig()
    config.seed_urls = ["https://example.org/list"]
    config.fields = [FieldDef(name="title", selector="h1.t")]

    loaded = from_yaml(to_yaml(config))
    assert loaded.passthrough["extract"]["fields"]["title"]["selector"] == "h1.t"
    assert "path" not in loaded.passthrough["extract"]["fields"]["title"]


def test_pagination_survives_round_trip_including_unmodelled_keys() -> None:
    """`source.pagination` 往返必须**逐键保留**（含 GUI 没建模的 `location`）。

    分页属「配了却没生效」里最难自查的一类：页码形态少了 `end` 就只抓一页、
    游标形态少了 `next_path` 就只抓一批 —— 任一键被往返吞掉，任务会安静地少采。
    """
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    source = {
        "kind": "rest",
        "seeds": ["https://api.example/items"],
        "pagination": {
            "type": "page",
            "parameter": "offset",
            "start": 0,
            "end": 100,
            "step": 50,
            "location": "body",
        },
    }
    loaded = from_yaml(
        "\n".join(
            [
                "source:",
                "  kind: rest",
                '  seeds: ["https://api.example/items"]',
                "  pagination:",
                "    type: page",
                "    parameter: offset",
                "    start: 0",
                "    end: 100",
                "    step: 50",
                "    location: body",
                'extract: {mode: json, item_path: "$.items[*]"}',
                "",
            ]
        )
    )
    assert loaded.pagination == source["pagination"]

    again = from_yaml(to_yaml(loaded))
    assert again.pagination == source["pagination"], "往返不得丢键"


def test_legacy_cursor_pagination_without_type_is_kept() -> None:
    """历史游标写法（没有 `type`，只有 `next_path`）往返后必须一字不变。

    仓库内的基准任务与既有端到端用例都写作 `{next_path: $.next, parameter: cursor}`；
    序列化层若按 `type` 重建分页，就会把这类配置改写成别的形状。
    """
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    legacy = {"next_path": "$.next", "parameter": "cursor"}
    loaded = from_yaml(
        "\n".join(
            [
                "source:",
                "  kind: rest",
                "  pagination: {next_path: $.next, parameter: cursor}",
                "",
            ]
        )
    )
    assert loaded.pagination == legacy
    assert from_yaml(to_yaml(loaded)).pagination == legacy


@pytest.mark.parametrize("existing", [None, {}, {"mode": "hybrid"}, {"mode": "selector", "prompt": "keep"}])
def test_saved_local_task_only_omits_implicit_defaults(existing) -> None:
    import json

    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    raw: dict = {"project": {"name": "local", "task_id": "local-task"},
                 "source": {"kind": "file", "local_files": ["input.json"], "seeds": []}}
    if existing is not None:
        raw["http"] = {"user_agent": "Local/1.0"}
        raw["ai"] = {"extraction": existing}
        raw["project"]["intent"] = "auto"
    config = from_yaml(json.dumps(raw))
    saved = from_yaml(to_yaml(config)).passthrough
    assert saved["ai"].get("extraction") == existing
    assert saved["project"].get("intent") == raw["project"].get("intent")
    assert saved["http"].get("user_agent") == raw.get("http", {}).get("user_agent")
    assert config.passthrough == raw

    config.user_agent = "Edited/2.0"
    config.task_intent = "monitor"
    config.extraction_mode = "ai"
    config.ai_extraction_prompt = None if existing else "new"
    config.ai_chunk_strategy = "heading"
    config.ai_max_tokens_per_chunk = 1024
    restored = from_yaml(to_yaml(config))
    assert restored.user_agent == "Edited/2.0" and restored.task_intent == "monitor"
    assert restored.extraction_mode == "ai" and restored.ai_extraction_prompt == config.ai_extraction_prompt
    assert restored.ai_chunk_strategy == "heading" and restored.ai_max_tokens_per_chunk == 1024


@pytest.mark.parametrize("other", ["remote", "legacy", "different", "seeded", "legacy_seed", "no_inputs", "invalid"])
def test_implicit_gui_defaults_are_not_added_to_loaded_documents(other) -> None:
    import json

    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    raw: dict = {"project": {"name": "local", "task_id": "local-task"},
                 "source": {"kind": "file", "local_files": ["input.json"]}}
    if other == "legacy":
        del raw["project"]["task_id"]
    elif other == "remote":
        raw["source"] = {"kind": "crawl", "seeds": ["https://example.invalid/"]}
    elif other == "seeded":
        raw["source"]["seeds"] = ["file:///input.json"]
    elif other == "legacy_seed":
        raw["seed_urls"] = ["file:///input.json"]
    elif other in {"no_inputs", "invalid"}:
        raw["source"]["local_files"] = [] if other == "no_inputs" else ["input.json", ""]
    config = from_yaml(json.dumps(raw))
    if other == "different":
        config.task_id = "new-task"
    saved = from_yaml(to_yaml(config)).passthrough
    # A loaded document keeps whatever it had (including omission): saving must
    # not add GUI defaults that would change its plan or what it fetches.
    assert "user_agent" not in saved["http"]
    assert "intent" not in saved["project"]
    assert "extraction" not in saved.get("ai", {})
    fresh = from_yaml(to_yaml(CrawlConfig())).passthrough
    assert fresh["http"]["user_agent"] == CrawlConfig().user_agent
    assert fresh["project"]["intent"] == "auto"
    assert fresh["ai"]["extraction"]["mode"] == "selector"


def test_gui_round_trip_preserves_independent_updates_switches() -> None:
    import json

    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml
    from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan
    from omnicrawler.pipeline_ops.task_ir import TaskIR

    raw = {
        "project": {"name": "monitor", "workspace": "work/monitor"},
        "source": {"kind": "static_html", "seeds": ["https://example.org/list"]},
        "updates": {
            "enabled": True, "revisit_completed": False,
            "detect_same_url_changes": False, "keep_versions": False,
            "identity_fields": ["title"], "coverage": "observations",
        },
    }
    config = from_yaml(json.dumps(raw))
    saved = from_yaml(to_yaml(config)).passthrough
    assert saved["updates"] == raw["updates"]
    before = compile_task_plan(TaskIR.from_config(raw))
    after = compile_task_plan(TaskIR.from_config(saved))
    assert after.config["updates"] == before.config["updates"]


def test_gui_monitor_checkbox_toggle_still_sets_enabled_and_revisit_together() -> None:
    import json

    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml

    config = from_yaml(json.dumps({
        "source": {"kind": "static_html", "seeds": ["https://example.org"]},
        "updates": {"enabled": False, "revisit_completed": False},
    }))
    config.monitor_same_url = True
    switched = from_yaml(to_yaml(config)).passthrough["updates"]
    assert switched["enabled"] is True and switched["revisit_completed"] is True

    config = from_yaml(to_yaml(config))
    config.monitor_same_url = False
    switched = from_yaml(to_yaml(config)).passthrough["updates"]
    assert switched["enabled"] is False and switched["revisit_completed"] is False



def test_gui_roundtrip_preserves_field_freshness_seconds() -> None:
    import json

    from omnicrawler.gui.core.config_serializer import from_yaml, to_yaml
    from omnicrawler.pipeline_ops.plan_compiler import compile_task_plan
    from omnicrawler.pipeline_ops.task_ir import TaskIR

    raw = {
        "source": {"kind": "static_html", "seeds": ["https://example.org/"]},
        "extract": {"mode": "html", "fields": {
            "price": {"selector": ".p", "freshness_seconds": 60},
            "title": {"selector": "h1"},
        }},
    }
    first = from_yaml(json.dumps(raw))
    restored = from_yaml(to_yaml(first))
    fields = restored.passthrough["extract"]["fields"]
    assert fields["price"]["freshness_seconds"] == 60
    assert "freshness_seconds" not in fields["title"]
    by_name = {field.name: field for field in restored.fields}
    assert by_name["price"].freshness_seconds == 60 and by_name["title"].freshness_seconds is None
    before_plan = compile_task_plan(TaskIR.from_config(raw))
    after_plan = compile_task_plan(TaskIR.from_config(restored.passthrough))
    assert [node["id"] for node in after_plan.nodes] == [node["id"] for node in before_plan.nodes]
    assert next(node for node in after_plan.nodes if node["id"] == "project:price")["freshness_seconds"] == 60
