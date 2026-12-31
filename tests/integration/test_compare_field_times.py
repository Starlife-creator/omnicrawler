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


@pytest.fixture(scope="module")
def _ttl_source(tmp_path_factory):
    # The loopback server has stopped before any comparison. Every test below
    # resets all six timestamps, using only this disposable 200/304 pair.
    task, runs, _ = _run_sequence(tmp_path_factory.mktemp("field-clock"), "observations")
    return task, runs["A"], runs["B"]


def _ttl_args(source, *, replace=None, at="2024-01-01T00:02Z"):
    task, body, check = source
    stamps = ["2024-01-01T00:00:00Z"] * 3 + ["2024-01-01T00:01:00Z"] * 3
    if replace is not None:
        stamps[replace[0]] = replace[1]
    with closing(sqlite3.connect(task.parent / "work" / "state.sqlite3")) as db, db:
        for run, code, (start, response, end) in ((body, 200, stamps[:3]), (check, 304, stamps[3:])):
            assert db.execute("UPDATE runs SET started_at=?, finished_at=? WHERE run_id=?", (start, end, run)).rowcount == 1
            assert db.execute("UPDATE responses SET fetched_at=? WHERE run_id=? AND status_code=?",
                              (response, run, code)).rowcount == 1
    return ["compare-runs", "-c", str(task), body, check, "--field-ttl", "stock=120", "--freshness-at", at]


@pytest.mark.parametrize(("index", "bad"), [
    (0, "2024-01-01T01:00:00+00:60"),
    (1, "2024-01-01T01:00:00+0060"),
    (1, "2024-01-01T00:00:00-0000"),
    (1, "2024-01-01T00:00:00.0000001Z"),
    (1, "2024-01-01T00:01:00+00:00:60"),
    (2, "2024-01-01T00:00:00"),
    (3, "2024-01-01T00:01:00-00:00"),
    (4, "2024-01-01T00:01:00.0000001Z"),
    (4, "2024-01-01T01:01:00+00:60"),
    (5, "2024-01-01T00:01:00-00"),
])
def test_invalid_receipt_time_cannot_prove_a_field_age(_ttl_source, capsys, index, bad):
    args = _ttl_args(_ttl_source, replace=(index, bad))
    task, body, check = _ttl_source
    plain = _compare(task, body, check, capsys, times=False)
    main(args)
    report = json.loads(capsys.readouterr().out)
    clocks, result = report.pop("field_times"), report.pop("field_freshness")
    assert report == plain and len(clocks) == len(result["rows"]) == 2
    assert all(not row["fields"] and row["status"] == "unknown" for row in clocks)
    assert all(row["fields"]["stock"] == {"status": "unknown", "ttl_seconds": 120} for row in result["rows"])


@pytest.mark.parametrize("at", [
    "2024-01-01T00:02:00-00:00", "2024-01-01T01:02:00+00:60", "2024-01-01T00:02:00.0000001Z",
    "2024-01-01T00:02:00", "0001-01-01T00:00:00+01:00", "2024-01-01T00:02.5Z",
    "2024-01-01T00:02:00+00:00:00.0000001",
])
def test_invalid_eval_time_keeps_cli_input_error(_ttl_source, capsys, at):
    with pytest.raises(SystemExit) as stopped:
        main(["--json", *_ttl_args(_ttl_source, at=at)])
    result = json.loads(capsys.readouterr().out)
    assert stopped.value.code == result["exit_code"] == 1 and result["ok"] is False
    assert result["error"]["type"] == "ValueError" and result["error"]["is_retryable"] is False
    assert not result["output"] and "field_freshness" not in result


@pytest.mark.parametrize(("at", "status", "age"), [
    ("2024-01-01T00:02Z", "fresh", 120),
    ("20240101T054700+0545", "fresh", 120),
    ("2024-W01-1T00:02:30,5+00:00:30.5", "fresh", 120),
    ("2024-01-01T00:02:00.000000000Z", "fresh", 120),
    ("2024-01-01T00:02:00.000001Z", "stale", 120.000001),
])
def test_exact_eval_time_uses_only_the_body_not_the_recheck(_ttl_source, capsys, at, status, age):
    main(_ttl_args(_ttl_source, replace=(1, "2023-12-31T23:30:00-00:30"), at=at))
    report = json.loads(capsys.readouterr().out)
    field = _item(report)["fields"]["stock"]
    assert (field["observed_run_id"], field["checked_run_id"]) == _ttl_source[1:]
    assert len(report["field_freshness"]["rows"]) == 2
    for row in report["field_freshness"]["rows"]:
        entry = row["fields"]["stock"]
        assert entry["status"] == status and entry["age_seconds"] == age
        assert entry["observed_200_at"] == field["last_observed_200_at"]

def test_declared_field_freshness_is_default_and_explicit_override_wins(tmp_path, capsys):
    from datetime import datetime, timedelta

    task, runs, _ = _run_sequence(tmp_path, "observations")
    data = json.loads(task.read_text(encoding="utf-8"))
    data["extract"]["fields"]["stock"]["freshness_seconds"] = 60
    data["extract"]["fields"]["price"]["freshness_seconds"] = 600
    task.write_text(json.dumps(data), encoding="utf-8")
    plain = _compare(task, runs["A"], runs["B"], capsys)
    assert "field_freshness" not in plain
    seen = _item(plain)
    observed = datetime.fromisoformat(seen["fields"]["stock"]["last_observed_200_at"])
    checked = datetime.fromisoformat(seen["fields"]["stock"]["last_checked_304_at"])
    assert checked > observed
    at = (observed + timedelta(seconds=120)).isoformat()

    def freshness(*extra):
        main(["compare-runs", "-c", str(task), runs["A"], runs["B"], "--freshness-at", at, *extra])
        report = json.loads(capsys.readouterr().out)
        row = next(item for item in report["field_freshness"]["rows"] if item["identity"] == seen["identity"])
        return report["field_freshness"], row["fields"]

    result, fields = freshness()
    assert fields["stock"]["status"] == "stale" and fields["stock"]["ttl_seconds"] == 60
    assert fields["stock"]["age_seconds"] == 120 and fields["price"]["status"] == "fresh"
    assert fields["price"]["ttl_seconds"] == 600 and fields["price"]["age_seconds"] == 120
    assert fields["stock"]["observed_200_at"] == seen["fields"]["stock"]["last_observed_200_at"]
    assert result["rule_sources"] == {"stock": "declared", "price": "declared"}
    assert result["age_basis"] == "verified_200_observation"

    result, fields = freshness("--field-ttl", "stock=300")
    assert fields["stock"]["status"] == "fresh" and fields["stock"]["ttl_seconds"] == 300
    assert fields["price"]["status"] == "fresh" and fields["price"]["ttl_seconds"] == 600
    assert result["rule_sources"] == {"stock": "explicit", "price": "declared"}

    result, fields = freshness("--field-ttl", "stock=30", "--field-ttl", "price=60", "--field-ttl", "sku=300")
    assert set(fields) == {"stock", "price", "sku"}
    assert fields["price"]["status"] == "stale" and fields["stock"]["status"] == "stale"
    assert fields["sku"]["status"] == "fresh" and fields["sku"]["ttl_seconds"] == 300
    assert result["rule_sources"] == {"stock": "explicit", "price": "explicit", "sku": "explicit"}


