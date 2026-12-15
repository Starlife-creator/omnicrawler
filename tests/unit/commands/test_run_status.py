"""C-#7：``commands.run_status`` 状态分支与文本渲染直接单测。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from omnicrawler.commands import run_status


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "project.yaml"
    path.write_text(yaml.safe_dump({
        "project": {"name": "status-cmd", "workspace": str(tmp_path / "work")},
        "source": {"kind": "crawl", "seeds": ["http://127.0.0.1:1/x"]},
        "crawl": {"max_pages": 1, "max_depth": 0, "same_host": True},
        "http": {"user_agent": "StatusCmd/1.0", "respect_robots": False, "delay_seconds": 0},
    }, sort_keys=False), encoding="utf-8")
    return path


def test_fresh_workspace_reports_not_started(tmp_path: Path) -> None:
    path = _write_config(tmp_path)
    result = run_status.execute(str(path))
    assert result["crawl"]["status"] == "not_started"
    assert result["pdf"]["status"] == "not_configured"
    assert Path(result["config_path"]).name == "project.yaml"


def test_text_render_covers_status_totals_and_pdf(capsys) -> None:
    run_status._print_text({
        "crawl": {
            "latest_run": {"status": "succeeded", "started_at": "t0", "finished_at": "t1", "project_name": "p"},
            "totals": {"frontier": {"pending": 1, "done": 4, "failed": 1}, "records": 4, "artifacts": 2},
        },
        "pdf": {"status": "not_configured"},
        "config_path": "/tmp/project.yaml",
    })
    out = capsys.readouterr().out
    assert "采集状态" in out and "succeeded" in out
    assert "统计" in out and "已完成" in out and "失败" in out
    assert "5/6 (83%)" in out
    assert "提取记录" in out and "附件" in out
    assert "PDF 子项目" in out


def test_finished_queue_is_not_a_success_claim(capsys) -> None:
    run_status._print_text({"crawl": {"totals": {"frontier": {"failed": 1, "blocked": 2}}}})
    out = capsys.readouterr().out
    assert "含失败和拦截" in out and "3/3 (100%)" in out
    assert "已完成:    0" in out and "失败:    1" in out and "已拦截:    2" in out


def test_empty_queue_has_no_fabricated_percentage(capsys) -> None:
    run_status._print_text({"crawl": {"totals": {"frontier": {}}}})
    out = capsys.readouterr().out
    assert "已完成:    0" in out and "%" not in out


def test_status_without_a_matching_snapshot_does_not_guess_from_workspace(tmp_path: Path) -> None:
    from omnicrawler.state import StateStore

    path = _write_config(tmp_path)
    blind = {"observed_traversal": "unknown", "site_coverage": "unknown"}
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        for summary in ({}, {"coverage": {"run_id": "elsewhere", "observed_traversal": "observed_paths_exhausted"}}):
            run_id = state.start_run("old", str(path))
            assert "coverage_at_run_end" not in run_status.execute(str(path))["crawl"]
            state.finish_run(run_id, "succeeded", summary)
            assert run_status.execute(str(path))["crawl"]["coverage_at_run_end"] == blind


@pytest.mark.parametrize(("case", "expected"), [
    ("submission", "主请求提交额度已截断本轮采集"),
    ("failure_not_cut", "本轮记录 1 条错误"),
    ("page", "页数上限已截断本轮采集"),
    ("budget_and_error", "主请求提交额度已截断本轮采集；本轮记录 1 条错误"),
    ("active", None), ("other_run", None), ("other_status", None), ("coverage_old", None),
    ("other_export", None), ("legacy_no_export", None), ("bad_limit", None), ("bad_pending", None),
    ("bad_cut", None), ("inconsistent_queue", None), ("interrupted", None), ("invalid_error", None),
    ("missing_counts", None), ("current_only", None), ("cancelled_contradictory_cut", None),
    ("negative_processed", None), ("negative_errors", None), ("no_recorded_truncation", None),
])
def test_text_adds_only_proven_collection_end_notes(capsys, case, expected):
    last = {"run_id": "selected", "finished_at": "finished", "status": "succeeded"}
    budget = {"maximum": 1, "submitted": 1, "by_role": {"seed": 1}, "interrupted": False, "truncated": True}
    delivery = {"budget_exhausted": True, "page_budget_exhausted": False,
                "frontier_pending": 1, "effective_max_pages": 3, "submission_budget": budget}
    export = {"run_id": "selected", "delivery": delivery, "warnings": ["PRIVATE-STALE-WARNING"]}
    summary = {"run_id": "selected", "status": "succeeded", "processed": 1,
               "errors": 0, "frontier": {"pending": 1}, "export": export,
               "coverage": {"run_id": "selected", "observed_traversal": "partial"}}
    if case == "failure_not_cut":
        last["status"] = summary["status"] = "partial_success"
        summary["errors"] = 1
        summary["frontier"] = {"failed": 1}
        delivery.update(budget_exhausted=False, frontier_pending=0)
        budget.update(maximum=2, submitted=2, truncated=False, by_role={"seed": 2})
    elif case == "page":
        delivery.update(page_budget_exhausted=True, effective_max_pages=1)
        budget.update(maximum=2, truncated=False)
    elif case == "budget_and_error":
        last["status"] = summary["status"] = "partial_success"
        summary["errors"] = 1
    elif case == "active":
        last["finished_at"] = None
    elif case == "other_run":
        summary["run_id"] = "not-selected"
    elif case == "other_status":
        summary["status"] = "failed"
    elif case == "coverage_old":
        summary["coverage"]["run_id"] = "not-selected"
    elif case == "other_export":
        export["run_id"] = "not-selected"
    elif case == "legacy_no_export":
        summary.pop("export")
    elif case == "bad_limit":
        budget["maximum"] = True
    elif case == "bad_pending":
        delivery["frontier_pending"] = True
    elif case == "bad_cut":
        budget["truncated"] = 1
    elif case == "inconsistent_queue":
        summary["frontier"] = {"pending": 2}
    elif case == "interrupted":
        budget["interrupted"] = True
    elif case == "invalid_error":
        summary["errors"] = True
        delivery["budget_exhausted"] = False
    elif case == "missing_counts":
        summary.pop("processed")
    elif case == "current_only":
        summary = {}
    elif case == "cancelled_contradictory_cut":
        last["status"] = summary["status"] = "cancelled"
    elif case == "negative_processed":
        summary["processed"] = -1
    elif case == "negative_errors":
        summary["errors"] = -1
        delivery["budget_exhausted"] = False
    elif case == "no_recorded_truncation":
        delivery.pop("budget_exhausted")
    last["summary_json"] = json.dumps(summary)
    output = {"crawl": {"latest_run": last, "coverage_at_run_end": {"observed_traversal": "partial"},
                        "totals": {"frontier": {"pending": 2, "failed": 3}, "errors": 7}}}
    saved = json.dumps(output, sort_keys=True)
    run_status._print_text(output)
    shown = capsys.readouterr().out
    assert json.dumps(output, sort_keys=True) == saved
    assert "PRIVATE-STALE-WARNING" not in shown and "7 条错误" not in shown
    expected_lines = [f"  结束细节：{expected}"] if expected else []
    assert [line for line in shown.splitlines() if "结束细节：" in line] == expected_lines
