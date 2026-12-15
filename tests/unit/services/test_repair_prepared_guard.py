"""Refusing an interrupted repair must not initialize the observation store."""

import json
import sqlite3
from contextlib import closing

import pytest

from omnicrawler.quality import observation_store
from omnicrawler.services import repair_workflow


@pytest.mark.parametrize("action", ("preview", "apply", "observe", "close"))
@pytest.mark.parametrize("legacy_db", (False, True), ids=("absent-db", "legacy-db"))
def test_prepared_repair_refusal_preserves_observation_database(tmp_path, action, legacy_db):
    config = tmp_path / "task.yaml"
    (tmp_path / "fixture.html").write_text("<p>Offline</p>", encoding="utf-8")
    config.write_text(
        "project: {name: repair, workspace: work}\n"
        "source: {kind: file, local_files: [fixture.html]}\n"
        "ai: {mode: disabled}\n"
        "egress: {enabled: false}\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "work"
    workspace.mkdir()
    (workspace / ".session-use.lock").touch()
    active = workspace / ".repair-active.json"
    active.write_text(json.dumps({
        "format": 1, "config_path": str(config.resolve()), "phase": "prepared",
    }), encoding="utf-8")
    delivery = workspace / "prior-delivery.jsonl"
    delivery.write_text('{"status":"prior delivery"}\n', encoding="utf-8")
    database = workspace / "observation.sqlite3"
    if legacy_db:
        current_column = "    verified_streak         INTEGER NOT NULL DEFAULT 0,\n"
        assert current_column in observation_store._SCHEMA
        legacy = observation_store._SCHEMA.replace(current_column, "", 1)
        with closing(sqlite3.connect(database)) as connection:
            connection.executescript(legacy)
            with connection:
                connection.execute(
                    "INSERT INTO obs_candidates "
                    "(candidate_id,field,rule_type,observation_rounds,first_seen_ts,last_seen_ts) "
                    "VALUES ('legacy','title','css',7,1,2)"
                )

    def originals():
        files = [config, active, delivery, database, workspace / "observation.sqlite3-wal",
                 workspace / "observation.sqlite3-shm"]
        return {path: (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
                for path in files if path.is_file()}

    before = originals()
    with pytest.raises(ValueError, match="前次应用未完整提交，请先执行 repair rollback"):
        repair_workflow.execute(action, config_path=config)
    assert originals() == before
