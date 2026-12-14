"""Native local run, archive, observation, delivery, then historical preview. No dispatch or source discovery."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.services.application_service import ApplicationService


def _sample():
    now = datetime.now(UTC)
    rule = {"version": 1, "event": "M", "lot": "A", "source_file": "input.json", "material": "revised_agenda",
            "earliest_at": (now - timedelta(hours=1)).isoformat(), "latest_at": (now + timedelta(days=1)).isoformat(),
            "interval_seconds": 900, "cost_per_check": 3, "budget": 7}

    def event(n: int, material: bool):
        start = (now + timedelta(days=4 + n)).isoformat()
        revision = {"id": f"R{n}", "start_at": start, "replaces": f"R{n-1}" if n else None}
        doc = {"kind": "revised_agenda" if n else "agenda", "status": "published", "event": "M", "lot": "A",
               "id": f"doc-{n}", "revision": revision["id"], "start_at": start, "replaces": "doc-0" if n else None,
               "items": [{"id": "part-1", "title": "Budget review"}]}
        return {"event": "M", "lot": "A", "phase": "postponed" if n else "scheduled",
                "revision": revision, "agenda": doc if material else None}

    return rule, [event(0, True), event(1, False), event(1, True)]


def _collect(root, rule, rows, *, advance=None):
    cfg = root / "job.yaml"
    cfg.write_text(json.dumps({
        "project": {"task_id": "watch-agenda", "name": "Agenda", "workspace": "work"},
        "task": {"agenda_watch": rule}, "source": {"kind": "file", "local_files": ["input.json"]},
        "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {
            k: {"path": k, "preserve_null": True} for k in ("event", "lot", "phase", "revision", "agenda")}},
        "updates": {"enabled": True, "revisit_completed": True, "identity_fields": ["event", "lot"],
                    "coverage": "observations"},
        "incremental": {"archive_raw": True}, "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    source = root / "input.json"
    ids = []
    for n, row in enumerate(rows):
        if advance:
            advance(n)
        source.write_text(json.dumps({"items": [row], "observation": n}), encoding="utf-8")
        result = ApplicationService(cfg).run()
        assert result["status"] == "succeeded"
        ids.append(result["run_id"])
    source.unlink()  # today's input and the currently published output cannot stand in for an older receipt
    return cfg, ids


def _read(cfg, ids, capsys):
    capsys.readouterr()
    main(["compare-runs", "-c", str(cfg), ids[0], ids[-1], "--agenda-preview", "--json"])
    return json.loads(capsys.readouterr().out)


def _snapshot(root: Path):
    return {p.relative_to(root): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def _review(report):
    assert report["status"] == "needs_review" and report["intents"] == [] and report["sources"] == []
    assert not report["execution_authorized"] and not report["scheduled"]


def test_actual_observations_stop_only_with_a_separately_verified_revision(tmp_path, capsys):
    rule, rows = _sample()
    cfg, ids = _collect(tmp_path, rule, [*rows[:2], rows[1], rows[2], rows[2]])
    before = _snapshot(tmp_path)
    first = _read(cfg, ids[:2], capsys)
    assert first["status"] == "agenda_preview" and first["check_limit"] == 2
    assert first["forecast_only"] and not first["source_identity_authenticated"]
    assert first["source_fingerprint"] == first["sources"][0]["request_fingerprint"]
    assert not (first["execution_authorized"] or first["scheduled"] or first["network_requests"]
                or first["notifications_sent"] or first["applied"])
    intent, = first["intents"]
    assert intent["trigger_run"] == ids[1] and intent["state"] == "waiting"
    assert datetime.fromisoformat(intent["next_check_at"]) == datetime.fromisoformat(first["as_of"]) + timedelta(minutes=15)
    assert ids[3] not in json.dumps(first)
    assert _read(cfg, ids[:3], capsys)["intents"] == [intent]  # repeated label does not start a second wait
    complete = _read(cfg, ids[:4], capsys)
    item, = complete["intents"]
    assert item["id"] == intent["id"] and item["state"] == "matched" and item["next_check_at"] is None
    assert item["material"]["run_id"] == ids[3] and item["material"]["late"] is False
    assert _read(cfg, ids, capsys)["intents"] == [item]
    assert all(len(s["jsonl_sha256"]) == 64 for s in complete["sources"])
    assert len({s["request_fingerprint"] for s in complete["sources"]}) == 1
    assert not any(value in json.dumps(complete) for value in ("Budget review", "input.json", "file://", "doc-1"))
    assert _read(cfg, ids[:2], capsys) == first and _snapshot(tmp_path) == before


def test_explicit_second_postponement_replaces_once_then_withdrawal_cancels(tmp_path, capsys):
    rule, rows = _sample()
    again = {**rows[1], "revision": {"id": "R2", "replaces": "R1",
                                      "start_at": (datetime.now(UTC) + timedelta(days=7)).isoformat()}}
    cfg, ids = _collect(tmp_path, rule, [*rows[:2], again, {**again, "phase": "withdrawn"}])
    older, current = _read(cfg, ids[:3], capsys)["intents"]
    assert older["state"] == "superseded" and older["superseded_by"] == current["id"] != older["id"]
    assert older["stage_version"] == current["stage_version"] and older["next_check_at"] is None
    assert current["state"] == "waiting" and current["proposed_slot"] == 1
    final = _read(cfg, ids, capsys)
    assert final["intents"][1]["state"] == "withdrawn" and final["intents"][1]["stopped_by"] == ids[3]
    assert all(item["next_check_at"] is None for item in final["intents"])


def test_late_evidence_only_after_its_own_cutoff_never_rewrites_deadline(tmp_path, capsys, monkeypatch):
    from omnicrawler.core import utils

    class Clock(datetime):
        delta = timedelta()

        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + cls.delta

    rule, rows = _sample()
    monkeypatch.setattr(utils, "datetime", Clock)
    cfg, ids = _collect(tmp_path, rule, [*rows[:2], rows[1], rows[1], rows[2]],
                        advance=lambda n: setattr(Clock, "delta", timedelta(hours=[0, 0, 1, 25, 26][n])))
    assert _read(cfg, ids[:3], capsys)["intents"][0]["state"] == "no_future_slot"
    expired = _read(cfg, ids[:4], capsys)["intents"][0]
    assert expired["state"] == "expired_no_timely_evidence" and "material" not in expired
    later = _read(cfg, ids, capsys)["intents"][0]
    assert later["id"] == expired["id"] and later["state"] == expired["state"] and later["next_check_at"] is None
    assert later["material"]["late"] and later["material"]["run_id"] == ids[-1]
    assert _read(cfg, ids[:4], capsys)["intents"] == [expired]


@pytest.mark.parametrize("damage", [
    "phase_only", "earlier", "previous", "same_revision", "same_observation", "no_time_zone", "wrong_event",
    "no_evidence", "unknown_stage", "null_label", "same_clock", "non_integral_time",
    "wrong_lot", "stale_agenda", "wrong_parent", "label", "empty", "draft", "url", "revoked", "newer_without_intent",
])
def test_real_but_unqualified_material_never_creates_or_finishes_an_intent(tmp_path, capsys, damage):
    rule, rows = _sample()
    record = rows[1]
    material = rows[2]["agenda"]
    if damage == "phase_only":
        record["revision"] = rows[0]["revision"]
    elif damage == "no_evidence":
        record.pop("revision")
    elif damage == "unknown_stage":
        record["phase"] = "potential postponement"
    elif damage == "null_label":
        record["phase"] = None
    elif damage == "same_clock":
        record["revision"]["start_at"] = rows[0]["revision"]["start_at"].replace("+00:00", "Z")
    elif damage == "non_integral_time":
        record["revision"]["start_at"] = "2040-10-13T16:00:00.1234567Z"
    elif damage == "earlier":
        record["revision"]["start_at"] = rows[0]["revision"]["start_at"]
    elif damage == "previous":
        record["revision"]["replaces"] = "R5"
    elif damage == "same_revision":
        record["revision"]["id"] = "R0"
    elif damage == "same_observation":
        record["agenda"] = material
    elif damage == "no_time_zone":
        record["revision"]["start_at"] = "2040-10-13T16:00:00"
    elif damage == "wrong_event":
        material["event"] = "B"
    elif damage == "wrong_lot":
        material["lot"] = "B"
    elif damage == "stale_agenda":
        material["revision"] = "R0"
    elif damage == "wrong_parent":
        material["replaces"] = "doc-5"
    elif damage == "label":
        rows[2]["agenda"] = "revised_agenda"
    elif damage == "empty":
        material["items"] = []
    elif damage == "draft":
        material["status"] = "draft"
    elif damage == "url":
        material["items"][0]["title"] = "https://example.invalid/agenda"
    elif damage == "revoked":
        rows.insert(2, {**record, "phase": "withdrawn"})
    else:
        rows.pop(1)
    cfg, ids = _collect(tmp_path, rule, rows)
    _review(_read(cfg, ids, capsys))


@pytest.mark.parametrize("damage", [
    "rule_digest", "foreign_source", "deleted_seal", "other_delivery", "other_url", "trace", "run_status",
    "timeless", "wrong_member", "unknown_offset", "window_future", "rule_version",
    "missing_original", "no_window", "duration", "unknown_cost", "insufficient_budget", "policy_unknown",
])
def test_requires_predeclared_rule_and_all_original_and_delivery_receipts(tmp_path, capsys, damage):
    rule, rows = _sample()
    if damage == "foreign_source":
        rule["source_file"] = "another.json"
    elif damage == "timeless":
        rule["interval_seconds"] = 0
    elif damage == "wrong_member":
        rule["lot"] = "Z"
    elif damage == "unknown_offset":
        rule["latest_at"] = rule["latest_at"].replace("+00:00", "-00:00")
    elif damage == "window_future":
        rule["earliest_at"] = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
    elif damage == "rule_version":
        rule["version"] = True
    elif damage == "no_window":
        rule.pop("earliest_at")
    elif damage == "duration":
        rule["latest_at"] = (datetime.now(UTC) + timedelta(days=32)).isoformat()
    elif damage == "unknown_cost":
        rule["cost_per_check"] = True
    elif damage == "insufficient_budget":
        rule["budget"] = 2
    elif damage == "policy_unknown":
        rule["extra"] = "dispatch"
    cfg, ids = _collect(tmp_path, rule, rows)
    if damage == "rule_digest":
        cfg.write_text(cfg.read_text(encoding="utf-8").replace('"budget": 7', '"budget": 8'), encoding="utf-8")
    with closing(sqlite3.connect(tmp_path / "work/state.sqlite3")) as db, db:
        run = ids[-1]
        if damage == "deleted_seal":
            db.execute("DELETE FROM export_commits WHERE run_id=?", (ids[0],))
        elif damage == "other_delivery":
            db.execute("UPDATE stage_checkpoints SET payload_json=(SELECT payload_json FROM stage_checkpoints "
                       "WHERE run_id=? AND stage='export_input') WHERE run_id=? AND stage='export_input'", (ids[1], run))
        elif damage == "other_url":
            db.execute("UPDATE responses SET url='file:///other.json' WHERE run_id=?", (run,))
        elif damage == "trace":
            db.execute("UPDATE records SET evidence_json=json_remove(evidence_json, '$.revision') WHERE run_id=?", (run,))
        elif damage == "run_status":
            db.execute("UPDATE runs SET status='cancelled' WHERE run_id=?", (run,))
        elif damage == "missing_original":
            Path(db.execute("SELECT raw_path FROM responses WHERE run_id=?", (run,)).fetchone()[0]).unlink()
    before = _snapshot(tmp_path)
    _review(_read(cfg, ids, capsys))
    if damage in ("missing_original", "trace", "other_delivery"):
        # Later evidence, even damaged, cannot alter the earlier sealed decision.
        assert _read(cfg, ids[:2], capsys)["intents"][0]["state"] == "waiting"
    assert _snapshot(tmp_path) == before


def test_preview_refuses_ambiguous_cli_and_mixed_output(tmp_path):
    from omnicrawler.cli._handlers import _run_compare_runs
    from omnicrawler.cli._main import build_parser

    parser = build_parser()
    args = ["compare-runs", "-c", "missing.yaml", "a", "b", "--agenda-preview"]
    for extra in (["-o", str(tmp_path / "old")], ["--event-history", "phase"], ["--field-times"], ["-c", "other.yaml"],
                  ["--field-ttl", "phase=60"], ["--freshness-at", "2030-01-01T00:00:00Z"]):
        with pytest.raises(ValueError, match="议程"):
            _run_compare_runs(parser.parse_args(args + list(extra)))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("side", [0, 2])
@pytest.mark.parametrize("link", [
    "//example.invalid/doc.pdf", "/records/agendas/latest.pdf", "../link/agenda.pdf",
    "www.example.invalid/agenda.pdf", "agenda.pdf", "https://example.invalid/agenda",
])
def test_agenda_title_cannot_be_just_a_link_or_path(tmp_path, capsys, side, link):
    rule, rows = _sample()
    rows[side]["agenda"]["items"][0]["title"] = link
    cfg, ids = _collect(tmp_path, rule, rows)
    _review(_read(cfg, ids, capsys))


def test_supports_concrete_chinese_and_numbered_latin_subjects(tmp_path, capsys):
    rule, rows = _sample()
    rows[0]["agenda"]["items"][0]["title"] = "审议2027年预算"
    rows[2]["agenda"]["items"][0]["title"] = "Budget review 2027"
    cfg, ids = _collect(tmp_path, rule, rows)
    assert _read(cfg, ids, capsys)["intents"][0]["state"] == "matched"


@pytest.mark.parametrize("damage", [
    "run_finished_late", "no_finish", "two_finishes", "changed_details", "missing_start", "overlap", "split_deadline",
])
def test_success_requires_the_same_finish_event_and_unambiguous_historical_clock(tmp_path, capsys, damage):
    rule, rows = _sample()
    cfg, ids = _collect(tmp_path, rule, rows)
    with closing(sqlite3.connect(tmp_path / "work/state.sqlite3")) as db, db:
        run = ids[-1]
        late = (datetime.fromisoformat(rule["latest_at"]) + timedelta(hours=1)).isoformat()
        if damage == "run_finished_late":
            db.execute("UPDATE runs SET finished_at=? WHERE run_id=?", (late, run))
        elif damage == "no_finish":
            db.execute("DELETE FROM run_state_events WHERE reason='finish' AND run_id=?", (run,))
        elif damage == "two_finishes":
            db.execute("INSERT INTO run_state_events(run_id,from_state,to_state,reason,details_json,created_at) "
                       "SELECT run_id,from_state,to_state,reason,details_json,created_at FROM run_state_events "
                       "WHERE reason='finish' AND run_id=?", (run,))
        elif damage == "changed_details":
            db.execute("UPDATE run_state_events SET details_json='{}' WHERE reason='finish' AND run_id=?", (run,))
        elif damage == "missing_start":
            db.execute("DELETE FROM run_state_events WHERE reason='start' AND run_id=?", (run,))
        else:
            if damage == "overlap":
                late = db.execute("SELECT finished_at FROM runs WHERE run_id=?", (run,)).fetchone()[0]
                run = ids[1]
            db.execute("UPDATE run_state_events SET created_at=? WHERE reason='finish' AND run_id=?", (late, run))
    before = _snapshot(tmp_path)
    _review(_read(cfg, ids, capsys))
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("damage", [
    "late_setup", "early_export", "no_setup", "no_export", "delivery_before_source",
    "wrong_step", "delivery_after_finish", "other_run", "late_setup_at_trigger",
])
def test_rule_and_delivery_must_bracket_the_same_original_observation(tmp_path, capsys, damage):
    rule, rows = _sample()
    cfg, ids = _collect(tmp_path, rule, rows)
    run = ids[1] if damage == "late_setup_at_trigger" else ids[-1]
    with closing(sqlite3.connect(tmp_path / "work/state.sqlite3")) as db, db:
        start, end = db.execute("SELECT started_at,finished_at FROM runs WHERE run_id=?", (run,)).fetchone()
        if damage.startswith("late_setup"):
            db.execute("UPDATE stage_checkpoints SET updated_at=? WHERE run_id=? AND stage='setup'", (end, run))
        elif damage == "early_export":
            db.execute("UPDATE stage_checkpoints SET updated_at=? WHERE run_id=? AND stage='export'", (start, run))
        elif damage in ("no_setup", "no_export"):
            db.execute("DELETE FROM stage_checkpoints WHERE run_id=? AND stage=?", (run, damage[3:]))
        elif damage == "other_run":
            db.execute("UPDATE stage_checkpoints SET payload_json=(SELECT payload_json FROM stage_checkpoints "
                       "WHERE run_id=? AND stage='export') WHERE run_id=? AND stage='export'", (ids[0], run))
        else:
            key, value = {"delivery_before_source": ("$.started_at", start),
                          "wrong_step": ("$.step_id", "export:other"),
                          "delivery_after_finish": ("$.finished_at", rule["latest_at"])}[damage]
            db.execute("UPDATE stage_checkpoints SET payload_json=json_set(payload_json, ?, ?) "
                       "WHERE run_id=? AND stage='export'", (key, value, run))
    before = _snapshot(tmp_path)
    _review(_read(cfg, ids, capsys))
    assert _snapshot(tmp_path) == before
