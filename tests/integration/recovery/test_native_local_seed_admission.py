"""Native local setup cannot report successful resume of a prefix-only selection."""
import json
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.pipeline_ops.local_seed_admission import INCOMPLETE_ADMISSION
from omnicrawler.runtime.recovery import RecoveryCenter
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


def _task(at: Path) -> tuple[Path, dict]:
    for name in ("a", "b", "unused"):
        (at / f"{name}.json").write_text(json.dumps([{"id": name}]), encoding="utf-8")
    path = at / "task.json"
    raw = {
        "config_version": 2,
        "project": {"name": "declared-inputs", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["a.json", "b.json", "unused.json"],
                   "seeds": [(at / f"{name}.json").as_uri() for name in ("b", "a")]},
        "extract": {"mode": "json", "item_selector": "$[*]", "fields": {"id": {"path": "id"}}},
        "crawl": {"concurrency": 1, "max_depth": 0, "max_pages": 3},
        "outputs": {"csv": True, "jsonl": True, "xlsx": False},
    }
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path, raw


def test_failed_local_admission_is_atomic_and_full_restart_must_keep_selection(tmp_path, monkeypatch):
    path, raw = _task(tmp_path)
    config = load_config(path)
    database = config.workspace / "state.sqlite3"
    original = StateStore.enqueue
    calls = 0

    def interrupt(state, request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("controlled failure in owned fixture")
        return original(state, request, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(StateStore, "enqueue", interrupt)
        with pytest.raises(RuntimeError, match="controlled failure"):
            ApplicationService(path).run()

    with StateStore(database) as state:
        assert state.conn.execute("SELECT COUNT(*) FROM frontier").fetchone()[0] == 0
        assert state.latest_local_seed_admission()[0] == "pending"
        assert state.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    with pytest.raises(ValueError, match=INCOMPLETE_ADMISSION):
        ApplicationService(path).run(resume=True)
    recovery = RecoveryCenter(config)
    overview = recovery.overview()
    assert overview["recommended_action"] == "start_new"
    assert not overview["action_previews"]["continue"]["available"]
    for operation in (recovery.continue_incomplete, recovery.retry_failed):
        with pytest.raises(ValueError, match=INCOMPLETE_ADMISSION):
            operation()
    raw["source"]["seeds"] = [(tmp_path / "b.json").as_uri()]
    changed = tmp_path / "changed.json"
    changed.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match=INCOMPLETE_ADMISSION):
        ApplicationService(changed).run()
    with StateStore(database) as state:
        assert state.conn.execute("SELECT COUNT(*) FROM frontier").fetchone()[0] == 0
        assert state.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1

    assert ApplicationService(path).run(max_pages=1)["processed"] == 1
    assert ApplicationService(path).run(resume=True)["processed"] == 1
    with StateStore(database) as state:
        assert state.latest_local_seed_admission()[0] == "succeeded"
        assert [(row["status"], row["url"]) for row in state.conn.execute("SELECT status,url FROM frontier ORDER BY id")] == [
            ("done", (tmp_path / f"{name}.json").as_uri()) for name in ("b", "a")
        ]

def test_interrupted_new_admission_preserves_older_stopped_and_unrelated_work(tmp_path, monkeypatch):
    from omnicrawler.pipeline import Pipeline

    path, raw = _task(tmp_path)
    initial = tmp_path / "prior.json"
    initial_raw = json.loads(json.dumps(raw))
    initial_raw["source"]["seeds"] = [(tmp_path / "unused.json").as_uri()]
    initial.write_text(json.dumps(initial_raw), encoding="utf-8")
    completed = ApplicationService(initial).run()
    assert completed["status"] == "succeeded"
    original = load_config(path)
    with Pipeline(original) as pipeline:
        stopped = pipeline.run(should_stop=lambda: True)
    assert stopped["status"] == "cancelled"
    database = original.workspace / "state.sqlite3"
    with StateStore(database) as state:
        assert len(state.claim(1, worker="owned-worker")) == 1
        previous_rows = [tuple(r) for r in state.conn.execute("SELECT * FROM frontier ORDER BY id")]
        assert [r[0] for r in state.conn.execute("SELECT status FROM frontier ORDER BY id")] == [
            "done", "in_progress", "pending"
        ]
        previous_runs = [tuple(r) for r in state.conn.execute("SELECT * FROM runs ORDER BY rowid")]
    prior_delivery = {Path(p): Path(p).read_bytes() for p in completed["export"]["files"].values()}
    assert prior_delivery

    raw["updates"] = {"enabled": True, "revisit_completed": True}
    path.write_text(json.dumps(raw), encoding="utf-8")
    enqueue = StateStore.enqueue
    calls = 0

    def interrupt(state, request, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("interrupt after one owned enqueue")
        return enqueue(state, request, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(StateStore, "enqueue", interrupt)
        with pytest.raises(RuntimeError, match="interrupt after one owned enqueue"):
            ApplicationService(path).run()
    with pytest.raises(ValueError, match=INCOMPLETE_ADMISSION):
        ApplicationService(path).run(resume=True)
    with StateStore(database) as state:
        assert [tuple(r) for r in state.conn.execute("SELECT * FROM frontier ORDER BY id")] == previous_rows
        assert [tuple(r) for r in state.conn.execute("SELECT * FROM runs ORDER BY rowid")][:2] == previous_runs
    assert {p: p.read_bytes() for p in prior_delivery} == prior_delivery
