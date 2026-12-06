import json
from pathlib import Path

from omnicrawler.cli._main import main
from omnicrawler.state.state_store import StateStore


def test_preview_notifications_cli_reports_comparison(tmp_path: Path, capsys):
    path = tmp_path / "history.json"
    path.write_text(json.dumps({
        "previous_policy": {}, "proposed_policy": {"confirmations": 2},
        "history": [
            {"observed_at": "2026-12-06T00:00:00Z", "data": {"price": 1}},
            {"observed_at": "2026-12-06T00:01:00Z", "data": {"price": 2}},
        ],
    }), encoding="utf-8")
    main(["preview-notifications", str(path)])
    result = json.loads(capsys.readouterr().out)
    assert result["decisions"][1]["previous"]["status"] == "would_send"
    assert result["decisions"][1]["proposed"]["reason"] == "awaiting_confirmation"


def test_facets_cli_prints_object_not_repr(tmp_path: Path, capsys):
    workspace = tmp_path / "work"
    workspace.mkdir()
    config = tmp_path / "task.yaml"
    config.write_text("project: {name: fixture, workspace: work}\nsource: {kind: static_html, seeds: ['https://example.invalid/']}\n",
                      encoding="utf-8")
    with StateStore(workspace / "state.sqlite3") as state:
        run_id = state.start_run("fixture", str(config))
        with state.conn:
            state.conn.execute(
                "INSERT INTO records(record_id,source_url,record_type,created_at,data_json,"
                "evidence_json,run_id,request_fingerprint) VALUES(?,?,?,?,?,?,?,?)",
                ("local-1", "https://example.invalid/", "row", "2026-12-06", "{}", "{}", run_id, "fp"),
            )
        state.finish_run(run_id, "succeeded", {})
    main(["result-facets", "-c", str(config), "--run-id", run_id, "--status", "unassessed"])
    result = json.loads(capsys.readouterr().out)
    assert result["counts"] == {"valid": 0, "review": 0, "unassessed": 1}
    assert result["record_ids"] == ["local-1"]
