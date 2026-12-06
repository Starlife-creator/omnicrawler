import json

from omnicrawler.gui.core.history_io import update_latest_history_record
from omnicrawler.gui.core.workers import JsonlLoadWorker


def test_update_persists_all_rows_and_does_not_modify_previous_run(tmp_path):
    history = tmp_path / "history.jsonl"
    records = [
        {"task_id": "repeat", "history_run_id": str(i), "status": "running" if i == 5002 else "succeeded"}
        for i in range(5003)
    ]
    payload = b"".join(json.dumps(r).encode() + b"\n" for r in records)
    history.write_bytes(payload + b"legacy-not-json\n")
    update_latest_history_record(history, "repeat", "cancelled", "2026-01-01T00:00:01Z")
    lines = history.read_bytes().splitlines()
    assert len(lines) == 5004
    assert lines[-1] == b"legacy-not-json"
    assert [json.loads(row) for row in lines[:5002]] == records[:5002]
    latest = json.loads(lines[-2])
    assert latest["history_run_id"] == "5002"
    assert latest["status"] == "cancelled"
    sample, total = JsonlLoadWorker(history, sample_limit=3).work()
    assert total == 5004
    assert [record["history_run_id"] for record in sample] == ["5000", "5001", "5002"]
