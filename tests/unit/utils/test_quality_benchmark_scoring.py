"""质量基准打分：每一类缺陷都必须让分数掉下来。

`score_records` 是**纯函数**（记录 + 真值 → 分数），因此这里不启服务、不跑流水线，
直接用合成记录把四类问题逐一测出来：

1. 记录没采全 → 完整性下降；
2. 字段值与真值不符 → 准确性下降；
3. 记录缺 `source_url` → 来源证据比例下降；
4. 流水线自报的 `evidence._quality.completeness` 被如实汇总（与外部比对互证）。

另有 :mod:`tests.integration.test_quality_benchmark` 跑真实任务做端到端 ratchet。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from omnicrawler.services.quality_benchmark import (
    TASKS,
    BenchmarkTask,
    _task_config,
    score_records,
)

_TASK = BenchmarkTask(
    name="unit",
    pages=(),
    item_selector="div.item",
    fields=(("title", "h1"), ("price", "span")),
    expected=(
        {"title": "A", "price": "1"},
        {"title": "B", "price": "2"},
    ),
    expected_source_paths=("/x", "/x"),
    expected_source_origin="https://example.org",
)


def _record(title: str, price: str, *, url: str = "https://example.org/x", completeness: float = 1.0):
    return {
        "data": {"title": title, "price": price},
        "source_url": url,
        "evidence": {"_quality": {"completeness": completeness}},
    }


def test_perfect_records_score_full_marks() -> None:
    score = score_records(_TASK, [_record("A", "1"), _record("B", "2")])
    assert score.completeness == 1.0
    assert score.accuracy == 1.0
    assert score.evidence_ratio == 1.0
    assert score.ok is True


def test_missing_record_lowers_completeness() -> None:
    score = score_records(_TASK, [_record("A", "1")])
    assert score.completeness == 0.5
    assert score.matched_records == 1
    assert score.ok is False


def test_wrong_field_value_lowers_accuracy_only() -> None:
    score = score_records(_TASK, [_record("A", "999"), _record("B", "2")])
    assert score.completeness == 1.0, "记录条数是对的，完整性不应下降"
    assert score.accuracy == 0.75, "4 个期望字段里错了 1 个"
    assert score.ok is False


def test_missing_source_url_lowers_evidence_ratio() -> None:
    score = score_records(_TASK, [_record("A", "1", url=""), _record("B", "2")])
    assert score.evidence_ratio == 0.5
    assert score.ok is False


def test_pipeline_reported_completeness_is_aggregated() -> None:
    """流水线自报的字段完整度要如实汇总——它是与外部比对互证的另一侧。"""
    score = score_records(
        _TASK,
        [_record("A", "1", completeness=0.5), _record("B", "2", completeness=1.0)],
    )
    assert score.mean_field_completeness == 0.75
    assert score.ok is False


def test_records_without_quality_evidence_do_not_crash() -> None:
    score = score_records(_TASK, [{"data": {"title": "A", "price": "1"}}])
    assert score.mean_field_completeness == 0.0
    assert score.completeness == 0.5


def test_extra_records_do_not_inflate_scores() -> None:
    """多采到的记录不算「完整」——完整性以真值为准，避免以数量充数。"""
    score = score_records(_TASK, [_record("A", "1"), _record("Z", "9")])
    assert score.found_records == 2
    assert score.completeness == 0.5
    assert score.unexpected_records == 1


def test_extra_wrong_record_fails_even_when_all_expected_records_exist() -> None:
    score = score_records(
        _TASK,
        [_record("A", "1"), _record("B", "2"), _record("Z", "9")],
    )
    assert score.completeness == 1.0
    assert score.unexpected_records == 1
    assert score.duplicate_records == 0
    assert score.ok is False


def test_duplicate_record_is_not_overwritten_by_identity_index() -> None:
    score = score_records(
        _TASK,
        [_record("A", "1"), _record("A", "1"), _record("B", "2")],
    )
    assert score.completeness == 1.0
    assert score.unexpected_records == 1
    assert score.duplicate_records == 1
    assert score.ok is False


def test_wrong_source_path_is_not_accepted_as_evidence() -> None:
    score = score_records(
        _TASK,
        [_record("A", "1", url="https://wrong.example/not-x"), _record("B", "2")],
    )
    assert score.evidence_ratio == 0.5
    assert score.ok is False


def test_wrong_source_origin_is_not_accepted_as_evidence() -> None:
    score = score_records(
        _TASK,
        [_record("A", "1", url="https://wrong.example/x"), _record("B", "2")],
    )
    assert score.evidence_ratio == 0.5
    assert score.ok is False


def test_cursor_evidence_identifies_the_actual_page_without_matching_unrelated_query_keys() -> None:
    task = next(task for task in TASKS if task.name == "api-cursor-two-pages")
    origin = "https://fixture.example"
    records = [
        {"data": task.expected[0], "source_url": origin + "/?lang=en", "evidence": {"_quality": {"completeness": 1.0}}},
        {"data": task.expected[1], "source_url": origin + "/?lang=en&cursor=p2", "evidence": {"_quality": {"completeness": 1.0}}},
    ]
    assert score_records(task, records, source_origin=origin).ok
    for wrong_page in ("/", "/?cursor=p1", "/?cursor=p2&cursor=p1"):
        records[1]["source_url"] = origin + wrong_page
        score = score_records(task, records, source_origin=origin)
        assert score.evidence_ratio == 0.5 and not score.ok
        assert score.accuracy == score.completeness == 1.0

    renamed = replace(task, pagination=(("next_path", "$.next"), ("parameter", "after")))
    records[1]["source_url"] = origin + "/?after=p2"
    assert score_records(renamed, records, source_origin=origin).ok


def test_path_only_fixture_still_ignores_query_values() -> None:
    score = score_records(_TASK, [_record("A", "1", url="https://example.org/x?cursor=unused"), _record("B", "2")])
    assert score.ok


def test_missing_field_cannot_be_hidden_by_reported_full_completeness() -> None:
    score = score_records(
        _TASK,
        [_record("A", "", completeness=1.0), _record("B", "2")],
    )
    assert score.reported_completeness_violations == 1
    assert score.ok is False


def test_matching_is_independent_of_actual_record_order() -> None:
    expected = score_records(_TASK, [_record("A", "1"), _record("B", "2")]).to_mapping()
    reversed_records = score_records(_TASK, [_record("B", "2"), _record("A", "1")]).to_mapping()
    assert reversed_records == expected


def test_empty_records_score_zero() -> None:
    score = score_records(_TASK, [])
    assert score.completeness == 0.0
    assert score.accuracy == 0.0
    assert score.evidence_ratio == 0.0
    assert score.ok is False


def test_builtin_tasks_are_well_formed() -> None:
    """内置任务必须自带真值与抽取规则——否则基准没有可比对象。"""
    for task in TASKS:
        assert task.pages, f"{task.name} 没有页面"
        assert task.fields, f"{task.name} 没有字段"
        assert task.expected, f"{task.name} 没有期望结果"
        assert task.identity_fields, f"{task.name} 没有声明记录身份字段"
        seeds = {path for path, _ in task.pages}
        assert "/" in seeds, f"{task.name} 缺少种子页"
        assert not task.expected_source_paths or len(task.expected_source_paths) == len(task.expected)
        identities = {
            tuple(entry.get(name, "") for name in task.identity_fields)
            for entry in task.expected
        }
        assert len(identities) == len(task.expected), f"{task.name} 真值身份不唯一"
        for entry in task.expected:
            assert set(entry) == {name for name, _ in task.fields}, f"{task.name} 真值字段与抽取字段不一致"


def test_builtin_tasks_cover_the_shapes_the_benchmark_claims() -> None:
    """任务覆盖面本身要被机器检查 —— 否则"覆盖了哪些形态"只是口头声明。

    2026-09-14 扩展后的覆盖面：
    * HTML 多页（站内链接发现）；
    * HTML **分页**（`source.pagination` 的 `type=page` 通路）；
    * **API 游标**（`source.kind=rest` + `extract.mode=json` + `next_path`）；
    * 单页卡片（`static_html`，且字段分散在链接内外）。
    """
    assert {task.extract_mode for task in TASKS} == {"html", "json"}
    assert {"crawl", "static_html", "rest"} <= {task.source_kind for task in TASKS}
    assert any(task.pagination for task in TASKS), "缺少分页任务（source.pagination 无代表）"
    assert any(len(task.pages) > 2 for task in TASKS), "缺少多页任务"


def test_task_config_follows_the_declared_shape() -> None:
    """配置生成按形态走：json 任务用 `item_path` + `path` 字段；分页原样透传。"""
    json_task = next(task for task in TASKS if task.extract_mode == "json")
    cfg = _task_config(json_task, base_url="http://127.0.0.1:1/", workspace=Path("/w"))
    assert cfg["source"]["kind"] == "rest"
    assert cfg["extract"]["mode"] == "json"
    assert cfg["extract"]["item_path"] == json_task.item_path
    assert cfg["extract"]["fields"]
    assert all("path" in rule for rule in cfg["extract"]["fields"].values())

    paged_task = next(task for task in TASKS if task.pagination)
    paged_cfg = _task_config(paged_task, base_url="http://127.0.0.1:1/", workspace=Path("/w"))
    assert paged_cfg["source"]["pagination"] == dict(paged_task.pagination)
    # HTML 任务仍走选择器（不能被 json 分支污染）
    html_task = next(task for task in TASKS if task.extract_mode == "html")
    html_cfg = _task_config(html_task, base_url="http://127.0.0.1:1/", workspace=Path("/w"))
    assert html_cfg["extract"]["item_selector"] == html_task.item_selector
    assert all("selector" in rule for rule in html_cfg["extract"]["fields"].values())

