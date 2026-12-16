import json

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.services.workflow_diagnostics import read_runtime
from omnicrawler.state import StateStore


def test_step_boundaries_survive_failure_and_only_include_safe_summaries(tmp_path):
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: test, task_id: stable, workspace: work}\nsource: {seeds: [https://example.com]}\n")
    config = load_config(path)
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("test", str(path), task_id="stable")
        with state.observed_step(run, "fetch", "request") as result:
            result.update(response_bytes=10, http_status=200, cookie="SECRET")
        with pytest.raises(ValueError), state.observed_step(run, "extract", "request", parent_id="fetch:request"):
            raise ValueError("SECRET")
        report = read_runtime(config, run_id=run)
        fetch = next(step for step in report["steps"] if step["stage"] == "fetch")
        extract = next(step for step in report["steps"] if step["stage"] == "extract")
        assert fetch["started_at"] and fetch["finished_at"]
        assert fetch["duration_seconds"] >= 0
        assert fetch["response_bytes"] == 10
        assert extract["status"] == "failed"
        assert extract["error_type"] == "ValueError"
        assert extract["parent_id"] == fetch["step_id"]
        assert "SECRET" not in json.dumps(report)


def test_pipeline_records_actual_fetch_and_processor_boundaries(tmp_path, monkeypatch):
    from omnicrawler.core.models import FetchResult
    from omnicrawler.pipeline import Pipeline

    path = tmp_path / "task.yaml"
    path.write_text("project: {name: steps, workspace: work}\nsource: {seeds: [https://example.com]}\n"
                    "extract: {mode: html, fields: {title: {selector: h1}}}\noutputs: {jsonl: true, csv: false, xlsx: false}\n")
    config = load_config(path)
    body = b"<html><h1>Verified</h1></html>"
    monkeypatch.setattr(Pipeline, "_fetch_checked_impl",
                        lambda self, run, request, _observation: FetchResult(
        request, request.url, 200, {"content-type": "text/html"}, body, 0.01))
    with Pipeline(config) as pipeline:
        result = pipeline.run(max_pages=1)
        report = read_runtime(config, run_id=result["run_id"])
    assert result["status"] == "succeeded"
    fetch = next(step for step in report["steps"] if step["stage"] == "fetch")
    extract = next(step for step in report["steps"] if step["stage"] == "extract")
    assert fetch["response_bytes"] == len(body)
    assert extract["records"] == 1
    assert extract["parent_id"] == fetch["step_id"]


def _task(tmp_path):
    path = tmp_path / "task.yaml"
    path.write_text("project: {name: test, task_id: stable, workspace: work}\nsource: {seeds: [https://example.com]}\n")
    return load_config(path)


def test_browser_budget_diagnostic_is_a_literal_successful_fetch_observation(tmp_path):
    config = _task(tmp_path)
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("test", str(config.path), task_id="stable")
        with state.observed_step(run, "fetch", "browser") as step:
            step.update(browser_egress_budget_blocked=True, blocked_url="not a diagnostic field")
        with state.observed_step(run, "fetch", "malformed") as step:
            step["browser_egress_budget_blocked"] = 1
        state.save_checkpoint(run, "fetch", "step:imported", {"browser_egress_budget_blocked": 1})
        from omnicrawler.core.errors import TaskStoppedError

        for failure in (RuntimeError("body failed"), TaskStoppedError("cancelled"), KeyboardInterrupt()):
            key = type(failure).__name__
            with pytest.raises(type(failure)), state.observed_step(run, "fetch", key) as step:
                step["browser_egress_budget_blocked"] = True
                raise failure
            proof = state.checkpoint(run, "fetch", f"step:{key}")
            assert proof["status"] == "failed"
            assert "browser_egress_budget_blocked" not in proof["payload"]
        state.save_checkpoint(run, "fetch", "step:failed", {"browser_egress_budget_blocked": True}, status="failed")
        state.save_checkpoint(run, "extract", "step:not-fetch", {"browser_egress_budget_blocked": True})
    report = read_runtime(config, run_id=run)
    positives = [step["step_id"] for step in report["steps"] if "browser_egress_budget_blocked" in step]
    assert positives == ["fetch:browser"]
    assert "not a diagnostic field" not in json.dumps(report)


@pytest.mark.parametrize("control", ["same", "stop", "retired", "missing", "invalid_utf8", "drain_retired"])
def test_browser_budget_marker_is_not_committed_for_old_or_stopped_fetch(tmp_path, monkeypatch, control):
    from omnicrawler.core.models import CrawlRequest, FetchResult
    from omnicrawler.pipeline import Pipeline

    config = _task(tmp_path)
    with Pipeline(config) as pipe:
        run = pipe.state.start_run("test", str(config.path), task_id="stable")
        generation = pipe.run_control.reset()["generation"]
        if control != "missing":
            pipe.state.save_checkpoint(run, "setup", "setup", {"control_generation": generation})

        def fetch(_run_id, request, observation):
            observation["browser_egress_budget_blocked"] = True
            if control == "stop":
                pipe.run_control.request_stop()
            elif control == "retired":
                pipe.run_control.reset()
            elif control == "invalid_utf8":
                pipe.run_control.path.write_bytes(bytes([255]))
            elif control == "drain_retired":
                assert pipe.run_control.read()["generation"] == generation
                pipe._drain_retired = True
            return FetchResult(request, request.url, 200, {"content-type": "text/html"}, b"<p>Local</p>", 0)

        monkeypatch.setattr(pipe, "_fetch_checked_impl", fetch)
        req = CrawlRequest("https://example.invalid/fixture", render=True)
        assert pipe._fetch_checked(run, req).body == b"<p>Local</p>"
        assert pipe.state.browser_budget_blocked(run) is (control == "same")
        proof = pipe.state.checkpoint(run, "fetch", f"step:{req.fingerprint}")
        assert proof["status"] == "succeeded"
        assert ("browser_egress_budget_blocked" in proof["payload"]) == (control == "same")


def test_extract_steps_keep_distinct_validated_empty_evidence(tmp_path):
    config = _task(tmp_path)
    diagnostic = {"reason": "below_density_threshold", "candidate_blocks": 4, "accepted_blocks": 0}
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("test", str(config.path), task_id="stable")
        with state.observed_step(run, "extract", "native") as step:
            step.update(records=0, collection_state="confirmed_empty")
        with state.observed_step(run, "extract", "plugin") as step:
            step.update(records=0, collection_state="no_match", extraction_diagnostic=diagnostic)
        with state.observed_step(run, "extract", "legacy") as step:
            step.update(records=0)
        state.save_checkpoint(run, "fetch", "step:fetch", {"collection_state": "confirmed_empty", "records": 0})
    report = read_runtime(config, run_id=run)
    steps = {s.get("step_id"): s for s in report["steps"]}
    assert steps["extract:native"]["collection_state"] == "confirmed_empty"
    assert "extraction_diagnostic" not in steps["extract:native"]
    assert steps["extract:plugin"]["collection_state"] == "no_match"
    assert steps["extract:plugin"]["extraction_diagnostic"] == diagnostic
    assert "collection_state" not in steps["extract:legacy"]
    assert "collection_state" not in steps[None]
    stage = next(s for s in report["stages"] if s["stage"] == "extract")
    assert stage["extraction_summary"] == {
        "observed_steps": 3, "with_records": 0, "confirmed_empty": 1, "no_match": 1,
        "failed": 0, "running": 0, "unknown": 1, "no_match_reasons": {"below_density_threshold": 1},
    }


def test_workflow_counts_all_observed_steps_for_one_run_not_the_preview(tmp_path):
    from hashlib import sha256

    from omnicrawler.services.task_tools import TaskAction, execute

    config = _task(tmp_path)
    database = config.workspace / "state.sqlite3"
    with StateStore(database) as state:
        run = state.start_run("test", str(config.path), task_id="stable")
        with state.conn:
            state.conn.executemany(
                "INSERT INTO stage_checkpoints(run_id, stage, idempotency_key, status, payload_json, updated_at) "
                "VALUES (?, 'extract', ?, 'succeeded', ?, '2000-01-01')",
                ((run, f"step:{i}", '{"records":3}') for i in range(500)),
            )
        for key, reason in (("a", "no_candidate_blocks"), ("b", "empty_response"), ("c", "empty_response")):
            with state.observed_step(run, "extract", key) as step:
                step.update(records=0, collection_state="no_match", extraction_diagnostic={"reason": reason})
        empty = {"records": 0, "collection_state": "confirmed_empty"}
        state.save_checkpoint(run, "extract", "step:empty", empty)
        state.save_checkpoint(run, "extract", "step:failed", empty, status="failed")
        state.save_checkpoint(run, "extract", "step:running", empty, status="running")
        state.save_checkpoint(run, "extract", "stage-summary", empty)
        state.save_checkpoint(run, "export", "step:export", empty, status="failed")
        later = state.start_run("test", str(config.path), task_id="stable")
        foreign = state.start_run("test", str(config.path), task_id="different")
        for other in (later, foreign):
            state.save_checkpoint(other, "extract", "step:empty", empty)
    before = sha256(database.read_bytes()).digest()
    digest = sha256(config.path.read_bytes()).hexdigest()
    action = TaskAction("workflow", config.path, digest, {"run_id": run})
    report = execute(action)
    assert report == execute(action)
    assert report["runtime"]["steps_truncated"] and len(report["runtime"]["steps"]) == 500
    extract = next(s for s in report["stages"] if s["id"] == "extract")
    assert extract["runtime_detail"]["extraction_summary"] == {
        "observed_steps": 506, "with_records": 500, "confirmed_empty": 1, "no_match": 3,
        "failed": 1, "running": 1, "unknown": 0, "no_match_reasons": {"no_candidate_blocks": 1, "empty_response": 2},
    }
    assert "506" in extract["check"] and "未匹配" in extract["check"]
    assert read_runtime(config)["run_id"] == later
    with pytest.raises(ValueError, match="不属于"):
        read_runtime(config, run_id=foreign)
    assert sha256(database.read_bytes()).digest() == before


def test_unknown_and_malformed_extract_steps_cannot_claim_empty_or_leak_diagnostics(tmp_path):
    config = _task(tmp_path)
    no_match = {"records": 0, "collection_state": "no_match"}
    reason = {"reason": "empty_response"}
    invalid = [
        {"records": "PRIVATE", "collection_state": "confirmed_empty"},
        {"records": False, "collection_state": "confirmed_empty"},
        {"records": 2, "collection_state": "confirmed_empty"},
        {"records": 0, "collection_state": ["PRIVATE"]},
        {"records": 0, "collection_state": "confirmed_empty", "extraction_diagnostic": reason},
        {"records": 0, "collection_state": "confirmed_empty", "private": "PRIVATE" * 10000},
        no_match, {**no_match, "extraction_diagnostic": {"reason": "PRIVATE"}},
        {**no_match, "extraction_diagnostic": {**reason, "text": "PRIVATE"}},
        {**no_match, "extraction_diagnostic": {**reason, "candidate_blocks": True}},
        {**no_match, "extraction_diagnostic": {**reason, "accepted_blocks": 1}},
        {**no_match, "extraction_diagnostic": {**reason, "candidate_blocks": 2**31}},
        {**no_match, "records": 2, "extraction_diagnostic": reason},
    ]
    with StateStore(config.workspace / "state.sqlite3") as state:
        run = state.start_run("test", str(config.path), task_id="stable")
        for i, payload in enumerate(invalid):
            state.save_checkpoint(run, "extract", f"step:invalid-{i}", payload)
        for i, raw in enumerate(('{"PRIVATE":', '["PRIVATE"]', 'null')):
            state.save_checkpoint(run, "extract", f"step:bad-{i}", {})
            with state.conn:
                state.conn.execute("UPDATE stage_checkpoints SET payload_json=? WHERE run_id=? AND idempotency_key=?",
                                   (raw, run, f"step:bad-{i}"))
    report = read_runtime(config, run_id=run)
    assert "PRIVATE" not in json.dumps(report)
    assert all("collection_state" not in s and "extraction_diagnostic" not in s for s in report["steps"])
    summary = report["stages"][0]["extraction_summary"]
    assert summary["observed_steps"] == summary["unknown"] == len(invalid) + 3
    assert not summary["no_match_reasons"]
