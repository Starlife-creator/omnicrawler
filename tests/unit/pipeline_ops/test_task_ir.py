"""C-#16：``pipeline_ops.task_ir`` 校验 / 能力推断 / 域名提取 / 片段编译直接单测。"""
from __future__ import annotations

import pytest

from omnicrawler.pipeline_ops.task_ir import (
    TaskIR,
    api_candidate_fragment,
    infer_capabilities,
    recording_fragment,
    source_domains,
)


def test_from_mapping_preserves_unknown_keys_in_extensions() -> None:
    ir = TaskIR.from_mapping({
        "source": {"seeds": ["https://example.com"]},
        "custom_section": {"note": "kept"},
    })
    assert ir.extensions["custom_section"] == {"note": "kept"}


def test_from_mapping_rejects_non_list_actions() -> None:
    with pytest.raises(ValueError, match="actions必须是数组"):
        TaskIR.from_mapping({"actions": {"click": "x"}})


def test_from_mapping_rejects_unknown_version() -> None:
    with pytest.raises(ValueError, match="高于当前支持"):
        TaskIR.from_mapping({"ir_version": 99, "source": {"seeds": ["https://example.com"]}})


def test_capabilities_coerced_to_strings() -> None:
    ir = TaskIR.from_mapping({"source": {"seeds": ["https://example.com"]}, "capabilities": [1, "browser"]})
    assert ir.capabilities == ["1", "browser"]


def test_infer_capabilities_matches_decls() -> None:
    assert "browser" in infer_capabilities({"source": {"kind": "browser"}})
    assert "ocr" in infer_capabilities({"processors": {"pdf": {"enabled": True, "skip_ocr": False}}})
    assert "ai" in infer_capabilities({"ai": {"mode": "local"}})
    assert "storage" in infer_capabilities({"storage": {"objects": {"backend": "s3"}}})
    assert "plugin" in infer_capabilities({"plugins": {"enabled": True}})
    assert "stream" in infer_capabilities({"source": {"kind": "websocket"}})


def test_default_plugin_search_paths_do_not_count_as_plugin() -> None:
    capabilities = infer_capabilities({"plugins": {"paths": ["plugins/", "plugins_installed/"]}})
    assert "plugin" not in capabilities


def test_source_domains_dedupes_casefold_and_includes_login_url() -> None:
    ir = TaskIR.from_mapping({
        "source": {"seeds": ["https://Example.com/a", "https://example.com/b"]},
        "authorization": {"url": "https://login.EXAMPLE.com/session"},
    })
    assert source_domains(ir) == ["example.com", "login.example.com"]


def test_recording_fragment_requires_action_list_and_marks_browser() -> None:
    with pytest.raises(ValueError, match="actions必须是数组"):
        recording_fragment({"actions": {}})

    fragment = recording_fragment({
        "actions": [{"type": "click"}],
        "start_url": "https://example.com/start",
        "api_responses": [{"url": "https://example.com/api"}],
    })
    assert fragment["capabilities"] == ["browser"]
    assert fragment["source"]["seeds"] == ["https://example.com/start"]
    assert fragment["extensions"]["api_candidates"] == [{"url": "https://example.com/api"}]


def test_api_candidate_fragment_validates_url_and_method_whitelist() -> None:
    with pytest.raises(ValueError, match="缺少url"):
        api_candidate_fragment({})
    with pytest.raises(ValueError, match="不支持的 HTTP method"):
        api_candidate_fragment({"url": "https://example.com", "method": "TRACE"})

    fragment = api_candidate_fragment({
        "url": "https://example.com/api", "method": "post",
        "headers": {"X-Test": "1"}, "body": {"k": "v"},
        "item_path": "$.items[*]", "pagination": {"mode": "page"},
    })
    assert fragment["source"]["method"] == "POST"
    assert fragment["source"]["headers"] == {"X-Test": "1"}
    assert fragment["pagination"] == {"mode": "page"}
    assert fragment["extensions"]["api_candidate_evidence"]["url"] == "https://example.com/api"


def test_cleared_goal_shadows_only_the_loaded_legacy_description() -> None:
    task = {"description": "Original", "requested_fields": ["sku", "amount"]}
    ir = TaskIR.from_mapping(TaskIR.from_config({"task": task}).to_mapping())
    assert ir.goal["description"] == "Original"
    ir.goal["description"] = ""
    restored = ir.to_config()
    assert restored["project"]["description"] == ""
    assert restored["task"] == task
    assert TaskIR.from_config(restored).goal["description"] == ""


@pytest.mark.parametrize("task", [{}, {"requested_fields": ["sku"]}, {"description": ""}])
def test_empty_goal_does_not_invent_a_description_for_untouched_tasks(task: dict) -> None:
    ir = TaskIR.from_config({"task": task})
    assert "description" not in ir.to_config()["project"]
    assert "description" not in ir.to_config({"task": {"description": "Base"}})["project"]


def test_from_config_round_trip_restores_seeds() -> None:
    ir = TaskIR.from_config({
        "project": {"name": "round-trip"},
        "source": {"kind": "crawl", "seeds": ["https://example.com"]},
        "crawl": {"max_pages": 4, "same_host": True},
    })
    restored = ir.to_config()
    assert restored["source"]["seeds"] == ["https://example.com"]
    assert restored["crawl"]["max_pages"] == 4

def test_cleared_pagination_is_not_resurrected_by_the_source_snapshot() -> None:
    raw = {
        "source": {
            "kind": "rest", "seeds": ["https://example.invalid/items"],
            "pagination": {"next_path": "$.next", "parameter": "page"},
            "future_option": {"keep": True},
        },
    }
    saved = TaskIR.from_config(raw).to_mapping()
    # Save files from the previous implementation mirrored pagination in both places.
    saved["source"]["pagination"] = raw["source"]["pagination"].copy()
    old_ir = TaskIR.from_mapping(saved)
    assert old_ir.to_config()["source"]["pagination"]["parameter"] == "page"

    old_ir.pagination.clear()
    restored = old_ir.to_config()
    assert "pagination" not in restored["source"]
    assert restored["source"]["future_option"] == {"keep": True}
    assert raw["source"]["pagination"] == {"next_path": "$.next", "parameter": "page"}


def test_pagination_replacement_does_not_merge_obsolete_parameters() -> None:
    raw = {"source": {"pagination": {"next_path": "$.next", "parameter": "page"}}}
    ir = TaskIR.from_config(raw)
    ir.pagination = {"next_path": "$.next_url"}
    assert ir.to_config()["source"]["pagination"] == ir.pagination

    base = {"source": {"pagination": {"next_path": "$.other", "parameter": "n"}}}
    ir.pagination.clear()
    assert ir.to_config(base)["source"]["pagination"] == base["source"]["pagination"]

    legacy = TaskIR.from_mapping({"source": {"pagination": {"next_path": "$.more"}}})
    assert legacy.to_config()["source"]["pagination"] == {"next_path": "$.more"}
