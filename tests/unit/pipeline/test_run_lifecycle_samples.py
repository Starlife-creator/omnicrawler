"""Deterministic run/stop/recovery samples. No real sites or external services."""
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.errors import TaskStoppedError
from omnicrawler.pipeline import Pipeline
from omnicrawler.runtime.recovery import RecoveryCenter
from omnicrawler.runtime.run_control import RunControl
from omnicrawler.sources.local_files import seed
from omnicrawler.state import StateStore


def _config(tmp_path):
    data = tmp_path / "input.csv"
    data.write_bytes(b"title,id\nFirst,1\n")
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: lifecycle-sample, workspace: ws}\n"
                      "source: {kind: file, local_root: ., local_files: [input.csv]}\n"
                      "crawl: {concurrency: 1, max_pages: 4, drain_timeout_seconds: 1}\n"
                      "outputs: {jsonl: false, csv: false, xlsx: false}\n", encoding="utf8")
    return load_config(config)


def test_stop_is_terminal_across_independent_control_writers(tmp_path, monkeypatch):
    pauser, stopper = RunControl(tmp_path), RunControl(tmp_path)
    first = pauser.reset()["generation"]
    read = pauser.read
    old_state_read, stop_completed = threading.Event(), threading.Event()

    def delayed_read():
        state = read()
        old_state_read.set()
        stop_completed.wait(0.25)
        return state

    with monkeypatch.context() as patch, ThreadPoolExecutor(2) as executor:
        patch.setattr(pauser, "read", delayed_read)
        pause = executor.submit(pauser.pause)
        assert old_state_read.wait(3)

        def stop():
            try:
                return stopper.request_stop()
            finally:
                stop_completed.set()
        stop_future = executor.submit(stop)
        pause.result(timeout=3)
        stop_future.result(timeout=3)
    for action in (pauser.pause, stopper.resume):
        state = action()
        assert state["stop_requested"] and not state["paused"] and state["generation"] == first
    assert pauser.reset()["generation"] != first and not stopper.read()["stop_requested"]


@pytest.mark.parametrize("limit", [-1, 1.5, True])
def test_invalid_sdk_page_budget_creates_neither_run_nor_seed_and_preserves_stop(tmp_path, limit):
    config = _config(tmp_path)
    with Pipeline(config) as pipeline:
        before = pipeline.run_control.request_stop()
        with pytest.raises(ValueError, match="max_pages"):
            pipeline.run(max_pages=limit)
        assert pipeline.run_control.read() == before
        assert not pipeline.state.rows("SELECT run_id FROM runs")
        assert not pipeline.state.rows("SELECT id FROM frontier")


def test_recovery_resume_links_the_interrupted_attempt_and_does_not_recommend_it_again(tmp_path):
    config = _config(tmp_path)
    with StateStore(config.workspace / "state.sqlite3") as state:
        old = state.start_run(config.project_name, str(config.path))
        for request in seed(config):
            state.enqueue(request)
        assert state.claim(1)
    center = RecoveryCenter(config)
    assert center.continue_incomplete()["recovered_runs"] == [old]
    with Pipeline(config) as pipeline:
        resumed = pipeline.run(resume=True, run_pdf=False)
        assert resumed["status"] == "succeeded"
        previous = pipeline.state.rows("SELECT status,json_extract(summary_json,'$.resumed_by') AS successor "
                                       "FROM runs WHERE run_id=?", (old,))[0]
        assert previous["status"] == "cancelled" and previous["successor"] == resumed["run_id"]
        assert pipeline.state.rows("SELECT 1 FROM run_state_events WHERE run_id=? AND reason='superseded_by_resume'", (old,))
    assert not center.overview()["action_previews"]["continue"]["available"]
    assert center.continue_incomplete()["recovered_runs"] == []


def test_running_read_exceeds_deadline_without_losing_lease_or_committing_late_result(tmp_path, monkeypatch):
    config = _config(tmp_path)
    entered, release, stale_rejected = threading.Event(), threading.Event(), threading.Event()
    pipeline = Pipeline(config)

    def slow_fetch(run_id, request):
        entered.set()
        assert release.wait(20), "test cleanup did not release fixture"
        # An in-progress read must still own a LIVE store when it wakes. But it
        # must not dispatch late business hooks or return a record for processing.
        assert pipeline.state.rows("SELECT 1 FROM runs WHERE run_id=?", (run_id,))
        try:
            pipeline._emit("after_fetch", run_id=run_id, request=request)
        except TaskStoppedError:
            stale_rejected.set()
            raise
        raise AssertionError("late fetch hook was not rejected")

    monkeypatch.setattr(pipeline, "_fetch_checked", slow_fetch)
    watchdog = threading.Timer(15, release.set)
    watchdog.start()
    try:
        result = pipeline.run(should_stop=entered.is_set, run_pdf=False)
        assert result["status"] == "cancelled" and result["processed"] == 0
        assert not release.is_set(), "run waited for the blocked read, not its drain deadline"
        assert pipeline.state.stats()["frontier"]["pending"] == 1
        with pytest.raises(RuntimeError, match="管线"):
            pipeline.run(resume=True)
        pipeline.close()
        assert not release.is_set(), "context close reintroduced the unbounded join"
        with pytest.raises(TimeoutError):
            Pipeline(config)
        release.set()
        assert pipeline._resources_closed.wait(5)
        assert stale_rejected.is_set()
        with Pipeline(config) as successor:
            assert successor.state.stats()["frontier"]["pending"] == 1
            assert successor.run(resume=True, run_pdf=False)["processed"] == 1
    finally:
        release.set()
        watchdog.cancel()
        pipeline.close()


@pytest.mark.parametrize("later_resume,other_task,expected", [(False, False, True), (True, True, True), (True, False, False)])
def test_legacy_history_suppresses_only_proven_successor(tmp_path, later_resume, other_task, expected):
    config = _config(tmp_path)
    with StateStore(config.workspace / "state.sqlite3") as state:
        old = state.start_run(config.project_name, str(config.path), task_id="A")
        assert state.recover_incomplete_runs() == [old]
        newer = state.start_run(config.project_name, str(config.path), task_id="B" if other_task else "A")
        state.save_checkpoint(newer, "setup", "setup", {"resume": later_resume})
        state.finish_run(newer, "succeeded", {"processed": 1})
    center = RecoveryCenter(config)
    assert center.overview()["action_previews"]["continue"]["available"] is expected
    assert center.continue_incomplete()["recovered_runs"] == ([old] if expected else [])
