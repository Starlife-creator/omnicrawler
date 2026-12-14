"""Event receipts from completed local JSON runs, not a scheduler or a notification simulation."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.quality.semantic_changes import stored_record_identity
from omnicrawler.services.application_service import ApplicationService


def _collect(root: Path, phases: list[object]):
    cfg = root / "job.yaml"
    cfg.write_text(json.dumps({
        "project": {"name": "Agenda", "task_id": "evidence-14", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["input.json"]},
        "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {
            key: {"path": key, "preserve_null": True} for key in ("event", "lot", "phase")
        }},
        "updates": {"enabled": True, "revisit_completed": True, "identity_fields": ["event", "lot"],
                    "coverage": "observations"},
        "incremental": {"archive_raw": True},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    runs = []
    source = root / "input.json"
    for i, value in enumerate(phases):
        rows: list[dict[str, object]] = [
            {"event": "B", "lot": "2", "phase": "proposed"}, {"event": "A", "lot": "1", "phase": "讨论"},
        ]
        if value != "no_row":
            item: dict[str, object] = {"event": "A", "lot": "2"}
            if value != "no_field":
                item["phase"] = value
            rows.append(item)
        source.write_text(json.dumps({"items": rows[::-1] if i % 2 else rows, "unused": i}), encoding="utf-8")
        result = ApplicationService(cfg).run()
        assert result["status"] == "succeeded"
        runs.append(result["run_id"])
    source.unlink()  # No re-reading the live input or reconstructing a history from today's page.
    return cfg, runs


def _read(cfg, runs, capsys):
    capsys.readouterr()
    main(["compare-runs", "-c", str(cfg), runs[0], runs[-1], "--event-history", "phase", "--json"])
    return json.loads(capsys.readouterr().out)


def _track(report, event="A", lot="2"):
    key = stored_record_identity({"event": event, "lot": lot}, identity_fields=("event", "lot"))
    return next(row for row in report["tracks"] if row["identity"] == key)


def _snapshot(root):
    return {p.relative_to(root): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def test_real_event_history_respects_lot_order_retraction_and_cutoff(tmp_path, capsys):
    cfg, runs = _collect(tmp_path, ["proposed", "获批", "scheduled", "postponed", "scheduled", "withdrawn"])
    workspace = tmp_path / "work"
    before = _snapshot(workspace)
    partial = _read(cfg, runs[:3], capsys)
    assert _track(partial)["current_stage"] == "scheduled"
    assert runs[-1] not in json.dumps(partial)
    report = _read(cfg, runs, capsys)
    assert report["status"] == "event_history" and report["profile"] == "source_stage_v1"
    assert report["identity_fields"] == ["event", "lot"] and report["stage_field"] == "phase"
    assert not report["applied"] and report["network_requests"] == 0 and not report["notifications_sent"]
    row = _track(report)
    assert row["current_stage"] == "withdrawn" and row["actual_performance"] == "not_established"
    assert [item["stage"] for item in row["history"]] == [
        "proposed", "approved", "scheduled", "postponed", "scheduled", "withdrawn",
    ]
    assert row["history"][:3] == _track(partial)["history"]
    assert len({item["version"] for item in row["history"]}) == 6
    assert row["history"][-1]["supersedes"] == row["history"][-2]["version"]
    assert _track(report, lot="1")["current_stage"] == "discussed"
    assert len({x["version"] for x in _track(report, "B")["history"]}) == 1
    assert _track(report, "B")["current_stage"] == "proposed"
    assert [x["run_id"] for x in report["sources"]] == runs
    assert all(len(x["content_sha256"]) == 64 for x in report["sources"])
    assert [x["position"] for x in row["history"]] == [3, 1, 3, 1, 3, 1]
    assert "input.json" not in json.dumps(report) and "file://" not in json.dumps(report)
    assert _read(cfg, runs, capsys) == report and _snapshot(workspace) == before


def test_disappearance_is_not_withdrawal_or_real_operation(tmp_path, capsys):
    cfg, runs = _collect(tmp_path, ["approved", "no_field", "no_row", None, "operated", "approved", "no_row"])
    report = _read(cfg, runs, capsys)
    row = _track(report)
    assert [item["state"] for item in row["history"]] == [
        "observed", "missing_field", "not_observed", "null", "unmapped", "observed", "not_observed",
    ]
    assert row["current_stage"] is None and row["actual_performance"] == "not_established"
    assert all(item["stage"] is None and item["version"] is None for item in row["history"] if item["state"] != "observed")
    assert row["history"][-2]["supersedes"] is None
    assert _track(report, "B")["current_stage"] == "proposed"
    assert "operated" not in json.dumps(report)


@pytest.mark.parametrize("damage", ["raw", "receipt", "trace", "scope", "failed", "wrong_task", "reversed", "late", "missing_stage_trace", "mixed",
                                     "duplicate_identity", "different_source"])
def test_no_stage_when_history_cannot_be_verified(tmp_path, capsys, damage):
    cfg, runs = _collect(tmp_path, ["proposed", "approved", "withdrawn"])
    path = tmp_path / "work" / "state.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        if damage == "raw":
            source = db.execute("SELECT raw_path FROM responses WHERE run_id=?", (runs[1],)).fetchone()[0]
            Path(source).write_bytes(b"changed")
        elif damage == "receipt":
            db.execute("DELETE FROM responses WHERE run_id=?", (runs[1],))
        elif damage == "trace":
            db.execute("UPDATE records SET evidence_json='{}' WHERE run_id=?", (runs[1],))
        elif damage == "scope":
            db.execute("UPDATE stage_checkpoints SET payload_json='{}' WHERE run_id=? AND stage='setup'", (runs[1],))
        elif damage == "failed":
            db.execute("UPDATE runs SET status='cancelled' WHERE run_id=?", (runs[1],))
        elif damage == "late":
            db.execute("UPDATE responses SET fetched_at='2075-03-10T05:00:00Z' WHERE run_id=?", (runs[1],))
        elif damage == "missing_stage_trace":
            db.execute("UPDATE records SET evidence_json=json_remove(evidence_json, '$.phase') WHERE run_id=?", (runs[1],))
        elif damage == "mixed":
            db.execute("UPDATE run_identities SET task_key='id:other' WHERE run_id=?", (runs[1],))
        elif damage == "duplicate_identity":
            sql = "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='record_observation'"
            observation = json.loads(db.execute(sql, (runs[1],)).fetchone()[0])
            observation["records"].append(observation["records"][0])
            db.execute("UPDATE stage_checkpoints SET payload_json=? WHERE run_id=? AND stage='record_observation'",
                       (json.dumps(observation), runs[1]))
        elif damage == "different_source":
            db.execute("UPDATE responses SET final_url='file:///other.json' WHERE run_id=?", (runs[1],))
        elif damage == "wrong_task":
            cfg.write_text(cfg.read_text(encoding="utf-8").replace("evidence-14", "different"), encoding="utf-8")
        else:
            runs.reverse()
    before = _snapshot(path.parent)
    report = _read(cfg, runs, capsys)
    assert report["status"] == "needs_review" and report["tracks"] == [] and not report["applied"]
    assert _snapshot(path.parent) == before


def test_event_history_cannot_enter_the_writer_or_combine_with_output(tmp_path):
    from omnicrawler.cli._main import build_parser

    parser = build_parser()
    args = ["compare-runs", "-c", "missing.yaml", "a", "b", "--event-history", "phase"]
    from omnicrawler.cli._handlers import _run_compare_runs

    for extra in (["-o", str(tmp_path / "old")], ["--field-times"], ["--event-history", "other"],
                  ["-c", "other.yaml"], ["--field-ttl", "phase=60"], ["--freshness-at", "2030-01-01T00:00:00Z"]):
        with pytest.raises(ValueError, match="事件"):
            _run_compare_runs(parser.parse_args(args + list(extra)))
    assert not list(tmp_path.iterdir())


def test_replay_only_reads_the_requested_window_and_never_guesses_reappearance(tmp_path, capsys, monkeypatch):
    from omnicrawler.state.field_observations import FieldHistory

    cfg, runs = _collect(tmp_path, ["proposed", "approved", "scheduled", "postponed", "withdrawn", "no_row",
                                    "proposed", "approved", "scheduled"])
    before = _snapshot(tmp_path / "work")
    opened = set()
    original = FieldHistory._verified_page

    def bound(history, run, url, fingerprint):
        opened.add(run)
        return original(history, run, url, fingerprint)

    monkeypatch.setattr(FieldHistory, "_verified_page", bound)
    assert _read(cfg, runs, capsys)["status"] == "needs_review"
    assert not opened
    partial = _read(cfg, runs[1:6], capsys)
    assert opened == set(runs[1:6])
    track = _track(partial)
    assert track["current_stage"] is None
    assert [s["stage"] for s in track["history"]] == ["approved", "scheduled", "postponed", "withdrawn", None]
    assert track["history"][3]["supersedes"] == track["history"][2]["version"]
    resumed = _track(_read(cfg, runs[1:7], capsys))
    assert resumed["history"][:-1] == track["history"]
    assert resumed["current_stage"] == "proposed" and resumed["history"][-1]["supersedes"] is None
    assert opened == set(runs[1:7])
    assert _snapshot(tmp_path / "work") == before


def test_default_comparison_still_uses_the_pre_window_field_clock(tmp_path, capsys):
    cfg, runs = _collect(tmp_path, ["approved", "no_field", "no_field"])
    # The opt-in window does not borrow the preceding approval.
    row = _track(_read(cfg, runs[1:], capsys))
    assert row["current_stage"] is None and all(x["state"] == "missing_field" for x in row["history"])
    args = ["compare-runs", "-c", str(cfg), *runs[1:]]
    main(args)
    plain = json.loads(capsys.readouterr().out)
    assert "tracks" not in plain and "field_times" not in plain
    main([*args, "--field-times"])
    report = json.loads(capsys.readouterr().out)
    clocks = report.pop("field_times")
    assert report == plain
    proof = next(entry for entry in clocks if entry["identity"] == "json_item|" + row["identity"])
    assert proof["fields"]["phase"]["presence"] == "absent"
    assert proof["fields"]["phase"]["observed_run_id"] == runs[0]


@pytest.mark.parametrize("damage", [
    "before", "after", "request", "duplicate_records", "duplicate_value", "trace_path", "trace_rule", "trace_raw",
    "identity_raw", "trace_item", "missing_but_claimed", "empty_summary", "unknown_coverage", "wrong_summary", "forged_fingerprint", "matching_alias",
])
def test_evidence_must_be_unambiguous_and_bound_before_reading_other_material(tmp_path, capsys, monkeypatch, damage):
    from omnicrawler.core import archived_source
    from omnicrawler.services import event_history

    cfg, runs = _collect(tmp_path, ["withdrawn", "approved", "no_field", "scheduled", "postponed"])
    workspace = tmp_path / "work"
    with closing(sqlite3.connect(workspace / "state.sqlite3")) as db, db:
        if damage in ("before", "after"):
            outside = runs[0] if damage == "before" else runs[-1]
            first = db.execute("SELECT id FROM responses WHERE run_id=?", (runs[1],)).fetchone()[0]
            db.execute("UPDATE responses SET id=CASE WHEN run_id=? THEN ? ELSE id*10 END", (outside, first*10 + 1))
        elif damage == "request":
            db.execute("UPDATE responses SET url='file:///other.json' WHERE run_id IN (?,?,?)", runs[1:4])
        elif damage == "matching_alias":
            db.execute("UPDATE responses SET url='file:///other.json',final_url='file:///other.json' "
                       "WHERE run_id IN (?,?,?)", runs[1:4])
        elif damage == "forged_fingerprint":
            db.execute("UPDATE responses SET request_fingerprint=? WHERE run_id IN (?,?,?)", ("a" * 64, *runs[1:4]))
        elif damage.startswith("duplicate_"):
            if damage == "duplicate_records":
                db.execute("UPDATE stage_checkpoints SET payload_json=?||substr(payload_json,2) "
                           "WHERE stage='record_observation' AND run_id=?", ('{"records":[],', runs[1]))
            else:
                db.execute("UPDATE stage_checkpoints SET payload_json=replace(payload_json,?,?) WHERE "
                           "stage='record_observation' AND run_id=?", ('"approved"', '"withdrawn","phase":"approved"', runs[1]))
        elif damage == "empty_summary":
            db.execute("UPDATE runs SET summary_json='{}' WHERE run_id=?", (runs[2],))
        elif damage == "unknown_coverage":
            db.execute("UPDATE runs SET summary_json=json_remove(summary_json,'$.coverage') WHERE run_id=?", (runs[2],))
        elif damage == "wrong_summary":
            db.execute("UPDATE runs SET summary_json=json_set(summary_json,'$.run_id',?) WHERE run_id=?", (runs[4], runs[2]))
        else:
            path, value = {
                "trace_path": ("$.phase.path", "other"), "trace_rule": ("$.phase.rule.path", "other"),
                "trace_raw": ("$.phase.raw_value", "withdrawn"), "identity_raw": ("$.lot.raw_value", "wrong"),
                "trace_item": ("$.item", 99), "missing_but_claimed": ("$.phase.matches", 1),
            }[damage]
            run = runs[2] if damage == "missing_but_claimed" else runs[1]
            db.execute("UPDATE records SET evidence_json=json_set(evidence_json,?,?) WHERE run_id=? "
                       "AND json_extract(data_json,'$.event')='A' AND json_extract(data_json,'$.lot')='2'", (path, value, run))
        assert db.total_changes > 0
    snapshot = _snapshot(workspace)
    opened = set()
    read = archived_source.read_archived_source

    def traced(root, workspace, row, *args, **kwargs):
        opened.add(row["run_id"])
        return read(root, workspace, row, *args, **kwargs)

    monkeypatch.setattr(archived_source, "read_archived_source", traced)
    monkeypatch.setattr(event_history, "read_archived_source", traced)
    report = _read(cfg, runs[1:4], capsys)
    assert not opened.difference(runs[1:4])
    if damage in {"before", "after", "request", "duplicate_records", "duplicate_value", "empty_summary",
                  "wrong_summary", "unknown_coverage", "matching_alias", "forged_fingerprint"}:
        assert not opened
    assert report["status"] == "needs_review" and report["tracks"] == [] and report["sources"] == []
    assert _snapshot(workspace) == snapshot


def test_single_direct_local_source_is_required_even_if_one_receipt_remains(tmp_path, capsys):
    cfg, runs = _collect(tmp_path, ["approved", "scheduled"])
    task = json.loads(cfg.read_text(encoding="utf-8"))
    before = _snapshot(tmp_path / "work")
    for declaration in (["input.json", "missing.json"], ["sub/input.json"], ["input.json", "input.json"]):
        task["source"]["local_files"] = declaration
        cfg.write_text(json.dumps(task), encoding="utf-8")
        report = _read(cfg, runs, capsys)
        assert report["reason"] == "requires_one_local_json_file" and not report["tracks"]
    assert _snapshot(tmp_path / "work") == before
