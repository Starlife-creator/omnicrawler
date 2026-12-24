from __future__ import annotations

import json

from omnicrawler.core.config import load_config
from omnicrawler.services.workflow_diagnostics import describe
from omnicrawler.templates.capture import config_digest


def test_stages_include_actions_pagination_attachments_without_secret_values(tmp_path):
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: stages, workspace: work}\nsource: {kind: browser, seeds: [https://example.org], pagination: {type: page, parameter: page, end: 2}}\nbrowser: {actions: [{action: fill, selector: '#query', value: SECRET}]}\ndownload: {enabled: true}\n", encoding="utf-8")
    config = load_config(path)
    report = describe(config)
    assert {step["id"] for step in report["stages"]} >= {"action-1", "pagination", "download", "export"}
    assert "SECRET" not in json.dumps(report)
    assert report["trial"]["state"] == "missing"
    config.workspace.mkdir(parents=True, exist_ok=True)
    proof = config.workspace / "preflight_acceptance.json"
    proof.write_text(json.dumps({"config_sha256": config_digest(config), "samples": [1], "summary": {"status": "succeeded"}}))
    assert describe(config)["trial"]["state"] == "matching_history"
    config.raw["source"]["seeds"] = ["https://example.org/new"]
    assert describe(config)["trial"]["state"] == "stale_or_incomplete"


def test_mixed_naive_and_aware_run_timestamps_do_not_crash_diagnostics(tmp_path):
    """★★ 持久化面里 naive 与 aware 混用时，诊断**不能把面板变成一次崩溃**。

    实测（2026-12-04）：`runs.started_at` / `finished_at` 是 SQLite 里的字符串面。
    旧版本 / 迁移 / 手工修库都可能留下**不带时区**的值。只要一个 naive、一个 aware，
    `(finished - started)` 就抛 TypeError；而那一处只接 `ValueError`
    ⇒ 异常冲出 `describe()`（外层只接 sqlite3.Error）⇒ 整个诊断面板崩掉。

    期望行为：耗时算不出就报 `None`（未知），而不是让诊断不可用 —— 其余字段仍然可读。
    """
    from omnicrawler.state import StateStore

    path = tmp_path / "task.yaml"
    path.write_text(
        "project: {name: mixed, task_id: chosen, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org]}\n",
        encoding="utf-8",
    )
    config = load_config(path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("mixed", str(path), task_id="chosen")
        state.finish_run(run, "succeeded", {})
        # 把 started_at 改成**不带时区**的形态（模拟旧版本写入的值）。
        naive_started = str(
            state.rows("SELECT started_at FROM runs WHERE run_id=?", (run,))[0]["started_at"]
        ).replace("+00:00", "")
        state.conn.execute("UPDATE runs SET started_at=? WHERE run_id=?", (naive_started, run))
        state.conn.commit()

    report = describe(config)
    assert report["runtime"]["state"] == "observed"
    # 旧实现在这里抛 TypeError，整个诊断面板不可用；修好后按「naive 即 UTC」算出耗时。
    assert isinstance(report["runtime"]["duration_seconds"], float), (
        "naive/aware 混用时必须仍然算得出耗时（旧实现直接抛 TypeError）"
    )
    assert report["runtime"]["duration_seconds"] >= 0


def test_unreadable_run_timestamps_report_unknown_duration(tmp_path):
    """★ 反向对照：**真读不懂**的时间戳必须报 None（未知），不能猜一个 0。

    「算不出」与「耗时 0 秒」是两件事 —— 后者会让用户以为任务瞬间就结束了。
    """
    from omnicrawler.state import StateStore

    path = tmp_path / "task.yaml"
    path.write_text(
        "project: {name: broken, task_id: chosen, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org]}\n",
        encoding="utf-8",
    )
    config = load_config(path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("broken", str(path), task_id="chosen")
        state.finish_run(run, "succeeded", {})
        state.conn.execute("UPDATE runs SET started_at='not-a-timestamp' WHERE run_id=?", (run,))
        state.conn.commit()

    report = describe(config)
    assert report["runtime"]["state"] == "observed"
    assert report["runtime"]["duration_seconds"] is None


def test_runtime_is_bound_to_task_and_reports_real_failures_without_secrets(tmp_path):
    from omnicrawler.state import StateStore
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: stages, task_id: chosen, workspace: work}\nsource: {kind: static_html, seeds: [https://example.org]}\n", encoding="utf-8")
    config = load_config(path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    assert describe(config)["runtime"]["state"] == "not_started"
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("stages", str(path), task_id="chosen")
        state.save_checkpoint(run, "fetch", "request", {"cookie": "SECRET"})
        state.add_error(run, None, "extract", ValueError("SECRET"), retryable=False)
        other = state.start_run("other", str(path), task_id="other")
        state.save_checkpoint(other, "export", "unrelated", {})
    report = describe(config)
    assert report["runtime"]["run_id"] == run
    assert "SECRET" not in json.dumps(report)
    assert next(s for s in report["runtime"]["stages"] if s["stage"] == "extract")["status"] == "failed"
    assert next(s for s in report["stages"] if s["id"] == "export")["runtime_status"] == "not_observed"


def test_more_than_500_steps_use_complete_counts_and_remain_run_scoped(tmp_path):
    from omnicrawler.services.workflow_diagnostics import read_runtime
    from omnicrawler.state import StateStore

    path = tmp_path / "task.yaml"
    path.write_text(
        "project: {name: long, task_id: chosen, workspace: work}\n"
        "source: {kind: static_html, seeds: [https://example.org]}\n",
        encoding="utf-8",
    )
    config = load_config(path)
    config.workspace.mkdir(parents=True, exist_ok=True)
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("long", str(path), task_id="chosen")
        for index in range(504):
            state.save_checkpoint(run, "extract", f"step:{index}", {
                "step_id": f"extract:{index}", "records": 0, "collection_state": "confirmed_empty",
            })
        state.save_checkpoint(run, "extract", "step:504", {
            "step_id": "extract:504", "records": 0, "collection_state": "no_match",
            "extraction_diagnostic": {"reason": "no_candidate_blocks", "candidate_blocks": 0},
        })
        other = state.start_run("long", str(path), task_id="other")
        for index in range(3):
            state.save_checkpoint(other, "extract", f"step:{index}", {
                "step_id": f"other:{index}", "records": 0, "collection_state": "confirmed_empty",
            })
    report = read_runtime(config)
    assert report["run_id"] == run
    assert len(report["steps"]) == 500 and report["steps_truncated"] is True
    extract = next(item for item in report["stages"] if item["stage"] == "extract")
    assert extract["step_status_counts"] == {"succeeded": 505}
    summary = extract["extraction_summary"]
    assert summary["observed_steps"] == 505
    assert summary["confirmed_empty"] == 504 and summary["no_match"] == 1
    assert summary["no_match_reasons"] == {"no_candidate_blocks": 1}
