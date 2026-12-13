"""Opt-in receipt-bound field clocks on real local HTTP observations."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.quality.semantic_changes import stored_record_identity
from tests.integration.test_field_observation_gap import _run_sequence


def _compare(task, a, b, capsys, *, times=True):
    main(["compare-runs", "-c", str(task), a, b, *(["--field-times"] if times else [])])
    return json.loads(capsys.readouterr().out)


def _item(report, sku="001"):
    identity = "json_item|" + stored_record_identity({"sku": sku}, identity_fields=("sku",))
    return next(row for row in report["field_times"] if row["identity"] == identity)


@pytest.mark.parametrize("notifications", [False, True])
def test_field_clocks_separate_receipts_from_notifications_and_field_presence(tmp_path, capsys, notifications):
    policy = {"confirmations": 2, "event_types": ["field_removed"],
              "semantic_fields": {"stock": {"kind": "status"}}} if notifications else None
    task, runs, notices = _run_sequence(tmp_path, "observations", policy=policy, repeat=True)
    assert not notices
    db_path = tmp_path / "work" / "state.sqlite3"
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        at = dict(db.execute("SELECT run_id,fetched_at FROM responses"))
        assert db.execute("SELECT count(*) FROM entity_observations WHERE run_id=?", (runs["D"],)).fetchone()[0] == (
            2 if notifications else 0
        )
    for pair in ("AB", "AC", "AD", "CD", "DE", "EF"):
        a, b = (runs[label] for label in pair)
        old = _compare(task, a, b, capsys, times=False)
        assert "field_times" not in old
        report = _compare(task, a, b, capsys)
        row = _item(report)
        assert row["status"] == "verified"
        fields = row["fields"]
        if pair in {"AB", "CD", "EF"}:
            assert report["changes"] == []
        last, check, presence = {
            "AB": ("A", "B", "value"), "AC": ("A", "B", "absent"),
            "AD": ("A", "B", "absent"), "CD": ("A", "B", "absent"),
            "DE": ("E", None, "null"), "EF": ("E", "F", "null"),
        }[pair]
        assert fields["stock"] == {
            "presence": presence,
            "last_observed_200_at": at[runs[last]], "observed_run_id": runs[last],
            "last_checked_304_at": at[runs[check]] if check else None,
            "checked_run_id": runs[check] if check else None,
        }
        if pair in {"AD", "CD"}:
            assert fields["price"]["last_observed_200_at"] == at[runs["C"]]
            assert fields["price"]["last_checked_304_at"] == at[runs["D"]]
        if pair == "EF":
            assert _item(report, "002")["fields"]["stock"]["presence"] == "value"
        clocks = report.pop("field_times")
        assert "127.0.0.1" not in json.dumps(clocks)
        assert report == old


def test_clock_receipts_fail_closed_without_repairing_history(tmp_path, capsys):
    task, runs, _ = _run_sequence(tmp_path, "observations")
    path = tmp_path / "work" / "state.sqlite3"

    def unknown():
        report = _compare(task, runs["A"], runs["D"], capsys)
        assert all(row["status"] == "unknown" and not row["fields"] for row in report["field_times"])
        assert len(report["field_times"]) == 2

    # Change this disposable fixture only. Verify each failure independently.
    for sql, params, undo, original in (
        ("UPDATE responses SET fetched_at=? WHERE run_id=?", ("2035-01-01T00:00:00", runs["D"]),
         "UPDATE responses SET fetched_at=? WHERE run_id=?", "SELECT fetched_at FROM responses WHERE run_id=?"),
        ("UPDATE responses SET content_sha256=? WHERE run_id=?", ("0" * 64, runs["C"]),
         "UPDATE responses SET content_sha256=? WHERE run_id=?", "SELECT content_sha256 FROM responses WHERE run_id=?"),
        ("UPDATE responses SET etag=? WHERE run_id=?", ('"other"', runs["D"]),
         "UPDATE responses SET etag=? WHERE run_id=?", "SELECT etag FROM responses WHERE run_id=?"),
        ("UPDATE stage_checkpoints SET payload_json=? WHERE run_id=? AND stage='fetch' AND idempotency_key NOT LIKE 'step:%'",
         ("{}", runs["D"]),
         "UPDATE stage_checkpoints SET payload_json=? WHERE run_id=? AND stage='fetch' AND idempotency_key NOT LIKE 'step:%'",
         "SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='fetch' AND idempotency_key NOT LIKE 'step:%'"),
        ("UPDATE responses SET request_fingerprint=? WHERE run_id=?", ("0" * 64, runs["D"]),
         "UPDATE responses SET request_fingerprint=? WHERE run_id=?",
         "SELECT request_fingerprint FROM responses WHERE run_id=?"),
    ):
        with closing(sqlite3.connect(path)) as db:
            value = db.execute(original, (params[1],)).fetchone()[0]
            db.execute(sql, params)
            db.commit()
        unknown()
        with closing(sqlite3.connect(path)) as db:
            db.execute(undo, (value, params[1]))
            db.commit()

    with closing(sqlite3.connect(path)) as db:
        raw = Path(db.execute("SELECT raw_path FROM responses WHERE run_id=?", (runs["C"],)).fetchone()[0])
    assert raw.parent == tmp_path / "work" / "raw"
    raw.write_bytes(b"changed")
    unknown()
    assert raw.read_bytes() == b"changed"


def test_clocks_do_not_follow_a_key_to_another_source_or_trust_a_rewritten_304(tmp_path, capsys):
    task, runs, _ = _run_sequence(tmp_path, "observations")
    path = tmp_path / "work" / "state.sqlite3"

    def rewrite(**kwargs):
        with closing(sqlite3.connect(path)) as db:
            row = db.execute("SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='record_observation'",
                             (runs["D"],)).fetchone()
            payload = json.loads(row[0])
            for item in payload["records"]:
                if "source" in kwargs:
                    item["data"].pop("stock")
                    item["source_url"] = kwargs["source"]
                else:
                    item["data"]["stock"] = None
            if "source" in kwargs:
                payload["final_url"] = kwargs["source"]
                db.execute("UPDATE responses SET final_url=? WHERE run_id=?", (kwargs["source"], runs["D"]))
            db.execute("UPDATE stage_checkpoints SET payload_json=? WHERE run_id=? AND stage='record_observation'",
                       (json.dumps(payload), runs["D"]))
            db.commit()

    rewrite()
    assert _item(_compare(task, runs["A"], runs["D"], capsys))["status"] == "unknown"
    rewrite(source="https://different.example/items")
    report = _compare(task, runs["A"], runs["D"], capsys)
    assert len(report["field_times"]) == 2
    assert all(row["status"] == "unknown" and row["fields"] == {} for row in report["field_times"])


def test_only_bound_field_traces_can_start_or_extend_a_clock(tmp_path, capsys):
    task, runs, _ = _run_sequence(tmp_path, "observations", repeat=True)
    path = tmp_path / "work" / "state.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        rid, original = db.execute(
            "SELECT record_id,evidence_json FROM records WHERE run_id=? AND json_extract(data_json, '$.sku')='001'",
            (runs["E"],),
        ).fetchone()
    # A genuine null needs an actual match with a null value. The earlier
    # false value must not be silently attributed to this latest 200 or 304.
    for mutation in ({"matches": 0}, {"clean_value": False}, {"source_url": "https://other.example/"}, {}):
        proof = json.loads(original)
        if mutation:
            proof["stock"].update(mutation)
        else:
            del proof["stock"]["clean_value"]
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE records SET evidence_json=? WHERE record_id=?", (json.dumps(proof), rid))
            db.commit()
        report = _compare(task, runs["A"], runs["F"], capsys)
        assert set(_item(report)["fields"]) == {"sku", "price"}
        assert _item(report, "002")["fields"]["stock"]["checked_run_id"] == runs["F"]


def test_requested_clocks_honor_ignored_columns_and_do_not_publish_unrelated_values(tmp_path, capsys, monkeypatch):
    from tests.integration import test_field_observation_gap as fixture

    service = fixture.ApplicationService

    def configured(path):
        config = json.loads(path.read_text(encoding="utf-8"))
        config["updates"]["ignored_fields"] = ["PrIcE"]
        path.write_text(json.dumps(config), encoding="utf-8")
        return service(path)

    monkeypatch.setattr(fixture, "ApplicationService", configured)
    task, runs, _ = _run_sequence(tmp_path, "observations")
    report = _compare(task, runs["A"], runs["D"], capsys)
    assert report["changes"] == []
    assert len(report["field_times"]) == 2
    for row in report["field_times"]:
        assert row["status"] == "verified" and set(row["fields"]) == {"sku", "stock"}
        assert "value" not in row["fields"]["sku"]
        assert "source_url" not in row and "sha256" not in row


def test_explicit_field_ttl_uses_200_not_304_and_never_revives_missing(tmp_path, capsys):
    from datetime import datetime, timedelta

    task, runs, _ = _run_sequence(tmp_path, "observations")
    seen = _compare(task, runs["A"], runs["B"], capsys)
    proof = _item(seen)["fields"]["stock"]
    observed = datetime.fromisoformat(proof["last_observed_200_at"])
    checked = datetime.fromisoformat(proof["last_checked_304_at"])
    assert checked > observed
    timestamp = (checked + timedelta(minutes=2)).isoformat()

    def fresh(before, after, as_of):
        main(["compare-runs", "-c", str(task), runs[before], runs[after],
              "--field-ttl", "stock=120", "--field-ttl", "not-observed=600", "--freshness-at", as_of])
        result = json.loads(capsys.readouterr().out)
        identity = _item(result)["identity"]
        return next(row for row in result["field_freshness"]["rows"] if row["identity"] == identity)["fields"]

    earlier = fresh("A", "B", (observed + timedelta(minutes=2)).isoformat())
    assert earlier["stock"]["status"] == "fresh" and earlier["stock"]["age_seconds"] == 120
    later = fresh("A", "B", timestamp)
    assert later["stock"]["status"] == "stale" and later["stock"]["age_seconds"] > 120
    assert later["not-observed"]["status"] == "unknown"
    missing = fresh("A", "C", timestamp)
    assert missing["stock"]["status"] == "missing"
    assert "age_seconds" not in missing["stock"]
