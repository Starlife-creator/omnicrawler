from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from omnicrawler.core.config import load_config
from omnicrawler.pipeline import Pipeline


def test_cancelled_collection_keeps_the_last_verified_delivery(tmp_path: Path) -> None:
    task = tmp_path / "task.yaml"
    workspace = tmp_path / "work"
    db = workspace / "state.sqlite3"
    for name, row in (("first.json", 1), ("second.json", 2), ("third.json", 3)):
        (tmp_path / name).write_text(json.dumps([{"id": row}]), encoding="utf-8")
    raw = {
        "project": {"name": "demo", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["first.json"]},
        "crawl": {"max_pages": 10, "concurrency": 1},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {"id": {"path": "id"}}},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }
    task.write_text(json.dumps(raw), encoding="utf-8")
    with Pipeline(load_config(task)) as pipeline:
        first = pipeline.run()
    assert first["status"] == "succeeded" and first["records"] == 1
    files = set(Path(v) for v in first["export"]["files"].values())
    assert {workspace / "output" / name for name in ("records.jsonl", "records.csv", "summary.json")} <= files
    untouched = {p: p.read_bytes() for p in files}
    raw["source"]["local_files"] = ["second.json", "third.json"]
    task.write_text(json.dumps(raw), encoding="utf-8")
    stopped = []
    with Pipeline(load_config(task)) as pipeline:
        def stop_after_first(event: str, info: dict) -> None:
            if event == "crawl_progress" and info["processed"] == 1:
                current = pipeline.state.latest_run()
                assert current is not None and current["run_id"] != first["run_id"]
                with closing(sqlite3.connect(db)) as conn:
                    assert conn.execute("SELECT count(*) FROM records WHERE run_id=?",
                                        (current["run_id"],)).fetchone()[0] == 1
                assert {p: p.read_bytes() for p in files} == untouched
                stopped.append(current["run_id"])
                pipeline.run_control.request_stop()

        cancelled = pipeline.run(callback=stop_after_first)
    assert stopped == [cancelled["run_id"]]
    assert cancelled["status"] == "cancelled"
    assert {p: p.read_bytes() for p in files} == untouched
    assert cancelled["export"]["delivery_outcome"] == {"status": "not_published", "reason": "cancelled"}
    assert not cancelled["export"].get("files")
    assert Path(cancelled["export"]["error_center"]["files"]["json"]).is_relative_to(workspace / "diagnostics")
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM export_commits WHERE run_id=?",
                            (cancelled["run_id"],)).fetchone()[0] == 0
