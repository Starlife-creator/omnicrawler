"""运行间「删除」语义的端到端验收——INV-008 修正后声明所引证据。

**为什么单开一个文件**：`docs/SECURITY_AND_COMPLIANCE.md` 的 INV-008 原先写作
「删除需连续确认」，实现列指向 `updates.confirm_missing_runs`、证据列指向
`test_v110_features.py` 的连续缺失测试。实测两者都不成立：

- `updates.confirm_missing_runs` 在 `src` 中**只有默认值与一条校验**，没有任何消费点；
- `test_v110_features.py` **全仓不存在**（INV-004 也引用同一不存在的文件）。

★ **后续（2026-09-30）**：那个零消费点的键已**删除**（连同它的校验与文档声明）——
保留一个**不生效的开关**只会误导（把它 2→5 会让人以为更保守）。若既有配置里仍有它，
会收到一条**未知字段警告**（不是错误）。"不轻判删除"的保护**不受影响**，它由本文件验证的
`compare_runs` 语义提供。

按用户裁决（2026-09-13，方案 B：修正声明）把该不变量改成**代码实际实现的行为**，
本文件即修正后声明所引用的证据。修正后的语义是：

1. 记录消失只在**两次运行对比**（`review.run_compare.compare_runs`）时判定；
   主路径 `state.track_semantic_changes` 只遍历本次记录，永远产不出 `removed`。
2. 且只有在**后一次运行正常完成**时才确认为 `removed`；后一次未完成
   （running / cancelled / failed）一律降级为 `possibly_removed` 且 `confirmed=False`
   —— 这是"不轻判删除"的保护，也是修正后 INV-008 的真实含义。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.state import StateStore

_URL = "https://example.org/list"
_REQUEST = CrawlRequest(_URL)


def _record(rid: int, title: str) -> ExtractedRecord:
    return ExtractedRecord(_URL, "item", {"id": rid, "title": title})


def _run(state: StateStore, records: list[ExtractedRecord]) -> str:
    """开一个 run 并落记录；是否调 `finish_run` 由调用方决定（用于构造"未完成"）。"""
    run_id = state.start_run("compare", "config.yaml")
    state.save_records(run_id, _REQUEST, records)
    return run_id


def test_disappeared_record_is_confirmed_removed_between_complete_runs(tmp_path: Path) -> None:
    """后一次运行正常完成 ⇒ 消失的记录被确认为 removed。"""
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _run(state, [_record(1, "A"), _record(2, "B")])
        state.finish_run(first, "succeeded", {})
        second = _run(state, [_record(1, "A")])
        state.finish_run(second, "succeeded", {})

        report = compare_runs(state, first, second)

    assert report["after_run_status"] == "succeeded"
    assert report["removed"] == 1, f"完整运行间应确认删除：{report}"
    assert report["possibly_removed"] == 0
    removed = [item for item in report["changes"] if item["change_type"] == "removed"]
    assert removed, f"应有一条 removed：{report['changes']}"
    assert removed[0]["identity"] == "item|id:2", f"被删的应是 id=2：{removed[0]}"
    assert removed[0]["confirmed"] is True


def test_unfinished_after_run_downgrades_deletion_to_possibly_removed(tmp_path: Path) -> None:
    """后一次运行**未完成** ⇒ 不得确认删除，降级为 possibly_removed。"""
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _run(state, [_record(1, "A"), _record(2, "B")])
        state.finish_run(first, "succeeded", {})
        # 不调 finish_run：该 run 仍是 running（等价于取消/中断后未收尾）
        interrupted = _run(state, [_record(1, "A")])

        report = compare_runs(state, first, interrupted)

    assert report["after_run_status"] == "running"
    assert report["removed"] == 0, f"后一次未完成时不得确认删除：{report}"
    assert report["possibly_removed"] == 1, f"应降级为 possibly_removed：{report}"
    items = [item for item in report["changes"] if item["change_type"] == "possibly_removed"]
    assert items, f"应有 possibly_removed 条目：{report['changes']}"
    assert items[0]["confirmed"] is False


def test_same_title_different_identity_is_not_merged(tmp_path: Path) -> None:
    """同名但业务上不同的记录必须保留为两条（身份按 id，不按标题）。"""
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _run(state, [_record(1, "同名")])
        state.finish_run(first, "succeeded", {})
        second = _run(state, [_record(2, "同名")])
        state.finish_run(second, "succeeded", {})

        report = compare_runs(state, first, second)

    assert report["added"] == 1, f"id=2 应视为新增：{report}"
    assert report["removed"] == 1, f"id=1 应视为移除：{report}"
    assert report["modified"] == 0, f"同名不同身份不应被当成同一条的修改：{report}"


def _observed_run(state: StateStore, records: list[ExtractedRecord], body: bytes, scope: str = "same") -> str:
    run_id = state.start_run("compare", "config.yaml")
    state.save_checkpoint(run_id, "setup", "setup", {"comparison_scope": scope})
    response = FetchResult(_REQUEST, _URL, 200, {"content-type": "application/json"}, body, 0)
    state.save_response(run_id, response, None)
    state.save_records(run_id, _REQUEST, records)
    state.save_record_observation(run_id, response, records)
    state.finish_run(run_id, "succeeded", state.stats(run_id))
    return run_id


def test_unchanged_response_preserves_snapshot_without_new_delivery(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _observed_run(state, [_record(1, "A"), _record(2, "B")], b"same")
        second = state.start_run("compare", "config.yaml")
        state.save_checkpoint(second, "setup", "setup", {"comparison_scope": "same"})
        response = FetchResult(_REQUEST, _URL, 200, {}, b"same", 0)
        assert state.save_response(second, response, None) is False
        assert state.reuse_record_observation(second, response)
        state.finish_run(second, "succeeded", {})
        assert not state.rows("SELECT 1 FROM records WHERE run_id=?", (second,))
        report = compare_runs(state, first, second)
        assert report["changes"] == []
        assert report["deletion_confirmation_reasons"] == []
        # A later real disappearance must not be hidden by cumulative history.
        third = _observed_run(state, [_record(1, "A")], b"changed")
        assert compare_runs(state, second, third)["removed"] == 1
        assert compare_runs(state, first, second)["changes"] == []


def test_observed_empty_page_confirms_real_deletion(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _observed_run(state, [_record(1, "A")], b"before")
        second = _observed_run(state, [], b"[]")
        assert compare_runs(state, first, second)["removed"] == 1


@pytest.mark.parametrize("summary", [
    {"export": {"delivery": {"budget_exhausted": True, "frontier_pending": 1}}},
    {"frontier": {"failed": 1}},
    {"frontier": {"running": 1}},  # Previously recognized spelling must stay conservative.
    {"frontier": {"future_queue_state": 1}},  # An unknown state is not proof of coverage.
    {"errors": 1},
])
def test_successful_but_incomplete_collection_cannot_confirm_deletion(tmp_path: Path, summary: dict) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _observed_run(state, [_record(1, "A"), _record(2, "B")], b"before")
        second = _observed_run(state, [_record(1, "A")], b"after")
        state.finish_run(second, "succeeded", summary)
        report = compare_runs(state, first, second)
        assert report["removed"] == 0
        assert report["possibly_removed"] == 1
        assert report["deletion_confirmation_reasons"]


@pytest.mark.parametrize("queue_state", ["in_progress", "blocked", "done"])
def test_cli_compares_saved_queue_coverage_not_the_later_drained_queue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], queue_state: str,
) -> None:
    config = tmp_path / "job.yaml"
    config.write_text(json.dumps({"project": {"workspace": str(tmp_path / "work")},
                                 "source": {"seeds": [_URL]}}), encoding="utf-8")
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        first = _observed_run(state, [_record(1, "A"), _record(2, "B")], b"before")
        # Real queue transitions; the extra page is metadata, never fetched.
        extra = CrawlRequest("https://example.invalid/other")
        assert state.enqueue(extra)
        assert [r.fingerprint for r in state.claim(1)] == [extra.fingerprint]
        if queue_state != "in_progress":
            state.mark_done(extra.fingerprint, status=queue_state)
        second = _observed_run(state, [_record(1, "A"), _record(3, "C")], b"after")
        state.mark_done(extra.fingerprint)
        assert state.stats()["frontier"] == {"done": 1}

    main(["--json", "compare-runs", "-c", str(config), first, second])
    report = json.loads(capsys.readouterr().out)
    complete = queue_state == "done"
    assert report["after_run_status"] == "succeeded"
    assert report["deletion_confirmation_reasons"] == ([] if complete else ["collection_incomplete"])
    assert (report["removed"], report["possibly_removed"]) == ((1, 0) if complete else (0, 1))
    assert {(item["identity"], item["change_type"], item["confirmed"]) for item in report["changes"]} == {
        ("item|id:2", "removed" if complete else "possibly_removed", complete), ("item|id:3", "added", True),
    }
    assert report["notification_summary"]["requires_review"] is (not complete)


def test_scope_change_forces_extraction_and_prevents_confirming_deletion(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _observed_run(state, [_record(1, "A"), _record(2, "B")], b"same")
        second = state.start_run("compare", "config.yaml")
        state.save_checkpoint(second, "setup", "setup", {"comparison_scope": "changed"})
        response = FetchResult(_REQUEST, _URL, 200, {}, b"same", 0)
        assert not state.reuse_record_observation(second, response)
        state.save_response(second, response, None)
        state.save_record_observation(second, response, [_record(1, "A")])
        state.finish_run(second, "succeeded", {})
        report = compare_runs(state, first, second)
        assert report["removed"] == 0
        assert "scope_changed_or_unknown" in report["deletion_confirmation_reasons"]


def test_legacy_incremental_run_without_observations_is_not_confirmed_empty(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _run(state, [_record(1, "A")])
        state.finish_run(first, "succeeded", {})
        second = state.start_run("compare", "config.yaml")
        state.save_response(second, FetchResult(_REQUEST, _URL, 200, {}, b"same", 0), None)
        state.finish_run(second, "succeeded", {})
        report = compare_runs(state, first, second)
        assert report["removed"] == 0
        assert report["possibly_removed"] == 1
        assert "observations_unverified" in report["deletion_confirmation_reasons"]


def test_reset_record_stage_discards_stale_observations(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        run_id = _observed_run(state, [_record(1, "A")], b"same")
        state.reset_record_stage(run_id)
        assert not state.checkpoint(run_id, "record_observation", _REQUEST.fingerprint)


def test_conditional_response_reuses_data_but_cannot_prove_discovery_coverage(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _observed_run(state, [_record(1, "A")], b"same")
        second = state.start_run("compare", "config.yaml")
        state.save_checkpoint(second, "setup", "setup", {"comparison_scope": "same"})
        response = FetchResult(_REQUEST, _URL, 304, {}, b"", 0)
        state.save_response(second, response, None)
        assert state.reuse_record_observation(second, response)
        state.finish_run(second, "succeeded", {})
        report = compare_runs(state, first, second)
        assert report["changes"] == []
        assert "conditional_response_coverage_unverified" in report["deletion_confirmation_reasons"]


def test_pages_not_revisited_and_partial_resume_cannot_confirm_deletion(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = _observed_run(state, [_record(1, "A")], b"first")
        other_request = CrawlRequest("https://example.org/page/2")
        other = FetchResult(other_request, other_request.url, 200, {}, b"other", 0)
        state.save_response(first, other, None)
        state.save_record_observation(first, other, [_record(2, "B")])
        second = _observed_run(state, [_record(1, "A")], b"second")
        report = compare_runs(state, first, second)
        assert report["removed"] == 0
        assert "previous_pages_not_revisited" in report["deletion_confirmation_reasons"]
        state.save_checkpoint(second, "setup", "setup", {
            "comparison_scope": "same", "resume": True, "revisit_completed": True,
        })
        report = compare_runs(state, first, second)
        assert report["removed"] == 0
        assert "partial_resume" in report["deletion_confirmation_reasons"]


@pytest.mark.parametrize(("source", "visited", "incomplete"), [
    ("explicit", "none", True), ("explicit", "same", False), ("explicit", "different", True),
    ("explicit", "other-run", True), ("explicit", "unverified", True),
    ("legacy-single", "none", True), ("legacy-single", "same", False), ("ordinary", "none", False),
])
def test_declared_pagination_uses_same_run_observations_not_queue_or_unrelated_links(
    tmp_path, source, visited, incomplete,
):
    with StateStore(tmp_path / "state.sqlite3") as state:
        before = _observed_run(state, [_record(1, "A"), _record(2, "B")], b"before")
        after = _observed_run(state, [_record(1, "A")], b"after")
        child = CrawlRequest("https://example.invalid/more")
        other = CrawlRequest("https://example.invalid/ordinary")
        parent = _REQUEST.fingerprint
        children = [child, other] if source == "explicit" else [child]
        state.save_discovery_edges(after, parent, [
            {"fingerprint": req.fingerprint, "decision": "depth_limit", "parent_fingerprint": parent}
            for req in children
        ])
        step = {"stop_reason": "depth_limit" if source == "ordinary" else "next_request_generated",
                "discovered": len(children), "rejected": len(children)}
        if source == "explicit":
            step["next_request_sha256"] = child.fingerprint
        state.save_checkpoint(after, "discover", "step:" + parent, step)
        if visited != "none":
            req = other if visited == "different" else child
            run = state.start_run("other", "other.yaml") if visited == "other-run" else after
            state.save_checkpoint(run, "record_observation", req.fingerprint, {"records": []},
                                  status="unverified" if visited == "unverified" else "succeeded")
        assert state.enqueue(child)
        assert state.claim(1)[0].fingerprint == child.fingerprint
        state.mark_done(child.fingerprint)
        report = compare_runs(state, before, after)
        assert ("pagination_target_unobserved" in report["deletion_confirmation_reasons"]) is incomplete
        assert (report["removed"], report["possibly_removed"]) == ((0, 1) if incomplete else (1, 0))
