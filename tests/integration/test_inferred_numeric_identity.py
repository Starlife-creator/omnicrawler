"""Inferred identities are page-scoped; upgrades must not invent changes or replay a receipt."""
from __future__ import annotations

import json
from contextlib import contextmanager

import pytest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.quality.semantic_changes import record_identity
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.state import StateStore
from omnicrawler.state import state_store_records as store

PAGE = "https://catalog.example.invalid/fixture"
NOTICE = {"rule_id": "example", "target_id": "local-target", "config_sha256": "local-policy",
          "policy": {"confirmations": 2, "fields": {"price": {"minimum_absolute_change": 1}}}}


@contextmanager
def old_keys(monkeypatch):
    # The historical fallback was field name + Python string representation.
    # Produce actual old observations, policy checkpoints and receipts; don't
    # manufacture a "correct" migrated checkpoint or change the production DB.
    with monkeypatch.context() as patch:
        patch.setattr(store, "stored_record_identity", lambda data, *a, **kw: f"id:{data['id']}")
        patch.setattr(store, "inferred_legacy_keys", lambda _: set())
        yield


def observe(db, pairs, *, url=PAGE, scope="scope", task="task", kind="item", notice=None):
    rid = db.start_run("data", "task.yaml", task_id=task)
    db.save_checkpoint(rid, "setup", "setup", {"comparison_scope": scope})
    records = [ExtractedRecord(url, kind, {"id": key, "price": price}) for key, price in pairs]
    req = CrawlRequest(url)
    response = FetchResult(req, url, 200, {}, b"fixture", 0)
    db.save_response(rid, response, None)
    db.save_record_observation(rid, response, records)
    db.save_records(rid, req, records)
    changes = db.track_semantic_changes(rid, records, notification=notice)
    db.finish_run(rid, "succeeded", {"frontier": {"pending": 0}})
    return rid, changes


def test_default_scalar_identity_is_exact_typed_and_ordinary_strings_stay_stable():
    def key(v):
        return record_identity({"id": v})

    assert key(42) == key(42.0) == "id:42" and key(0) == key(-0.0)
    assert key(True) == "id:True" and key("42") == "text:id:42"
    assert key(2**53 + 1) != key(float(2**53 + 1))
    assert len({key(v) for v in (False, 0, "0", "False", 1, True, "1", "True")}) == 8
    assert key("  A-42  ") == "id:A-42" and key("001") == "id:001"
    assert key(42) != key("42") != key("42.0")
    assert record_identity({"编号": 42.0}) == record_identity({"编号": 42})


def test_compare_and_observation_use_payload_not_ambiguous_old_strings(tmp_path, monkeypatch):
    path = tmp_path / "state.sqlite3"
    with StateStore(path) as db, old_keys(monkeypatch):
        numeric, _ = observe(db, [(42.0, 10), ("42", 20)])
        observe(db, [(42, 999)], url=PAGE + "?other")
        observe(db, [(42, 888)], scope="other")
        observe(db, [(42, 777)], task="other")
        observe(db, [(42, 666)], kind="other")
    with StateStore(path) as db:
        latest, changes = observe(db, [(42, 11), ("42", 22)])
        assert sorted((c["change_type"], c["before"]["price"], c["after"]["price"]) for c in changes) == [
            ("modified", 10, 11), ("modified", 20, 22)]
        cmp = compare_runs(db, numeric, latest)
        assert [cmp[k] for k in ("added", "removed", "modified")] == [0, 0, 2]
        assert all(c["confirmed"] for c in cmp["changes"])
        assert {c["identity"] for c in cmp["changes"]} == {"item|id:42", "item|text:id:42"}
        assert {c["identity"] for c in changes} == {"id:42", "text:id:42"}
        assert {r["identity"] for r in db.rows("SELECT identity FROM semantic_changes WHERE run_id=?", (latest,))} == {"id:42", "text:id:42"}
        end, changes = observe(db, [(42.0, 11), ("42", 22)])
        assert changes == [] and compare_runs(db, latest, end)["changes"] == []
        assert {r["identity"] for r in db.rows("SELECT identity FROM entity_observations WHERE run_id=?", (numeric,))} == {
            "id:42", "id:42.0"}


def test_prior_observation_with_wrong_scalar_type_is_not_a_baseline(tmp_path, monkeypatch):
    with StateStore(tmp_path / "state.sqlite3") as db:
        with old_keys(monkeypatch):
            first, _ = observe(db, [(42, 9)])
        second, [new] = observe(db, [("42", 9)])
        assert new["change_type"] == "added" and new["before"] is None
        result = compare_runs(db, first, second)
        assert (result["removed"], result["added"], result["modified"]) == (1, 1, 0)


def test_equivalent_conflicting_ids_are_not_overwritten(tmp_path, monkeypatch):
    with StateStore(tmp_path / "state.sqlite3") as db:
        with old_keys(monkeypatch):
            observe(db, [(42, "first"), (42.0, "other")])
        with pytest.raises(ValueError, match="conflicting records"):
            observe(db, [(42, "later")])
    with StateStore(tmp_path / "fresh.sqlite3") as db:
        _, changes = observe(db, [(42, 10), (42.0, 10), ("42", 10)])
        assert len(changes) == 2
        with pytest.raises(ValueError, match="冲突"):
            observe(db, [(42, 10), (42.0, 11)])


def test_prior_confirmation_survives_upgrade_and_old_receipt_replay_is_idempotent(tmp_path, monkeypatch):
    path = tmp_path / "state.sqlite3"
    with StateStore(path) as db, old_keys(monkeypatch):
        observe(db, [(42.0, 10)], notice=NOTICE)
        pending_run, _ = observe(db, [(42.0, 11)], notice=NOTICE)
        [old] = db.rows("SELECT event_id,status,body_json FROM target_deliveries")
        assert old["status"] == "suppressed" and json.loads(old["body_json"])["suppression_reason"] == "awaiting_confirmation"
    with StateStore(path) as db:
        # Replay the original old-format delivery. The frozen event ID is still
        # recognized; the old suppressed receipt is not replaced by a new one.
        db.reset_record_stage(pending_run)
        db.track_semantic_changes(pending_run, [ExtractedRecord(PAGE, "item", {"id": 42.0, "price": 11})],
                                  notification=NOTICE)
        assert db.rows("SELECT event_id,status,body_json FROM target_deliveries") == [old]
    # Independently exercise genuine carry-over of the original waiting confirmation.
    with StateStore(tmp_path / "separate.sqlite3") as db:
        with old_keys(monkeypatch):
            observe(db, [(42.0, 10)], notice=NOTICE)
            observe(db, [(42.0, 11)], notice=NOTICE)
        latest, changes = observe(db, [(42, 11)], notice=NOTICE)
        assert not changes
        events = [json.loads(r["body_json"]) for r in db.rows("SELECT body_json FROM target_deliveries WHERE status='pending'")]
        assert [(e["run_id"], e["details"]["before"]["price"], e["details"]["after"]["price"]) for e in events] == [(latest, 10, 11)]


def test_ambiguous_old_numeric_and_text_policy_does_not_send_a_false_confirmation(tmp_path, monkeypatch):
    with StateStore(tmp_path / "state.sqlite3") as db:
        with old_keys(monkeypatch):
            observe(db, [(42, 10)], notice=NOTICE)
            observe(db, [("42", 11)], notice=NOTICE)
        latest, _ = observe(db, [("42", 12)], notice=NOTICE)
        receipts = [json.loads(r["body_json"]) for r in db.rows("SELECT body_json FROM target_deliveries")]
        [transition] = [e for e in receipts if e["run_id"] == latest]
        assert not transition["notification_eligible"]
        assert transition["suppression_reason"] == "historical_identity_unverified"


@pytest.mark.parametrize("damaged", ["null", "[]", "{", '{"other":"wrong record"}'])
def test_damaged_historical_payload_fails_closed_instead_of_becoming_an_addition(tmp_path, monkeypatch, damaged):
    with StateStore(tmp_path / "state.sqlite3") as db:
        with old_keys(monkeypatch):
            observe(db, [(42, 10)], notice=NOTICE)
        db.conn.execute("UPDATE entity_observations SET data_json=?", (damaged,))
        db.conn.commit()
        with pytest.raises(ValueError, match="Cannot verify historical identity"):
            observe(db, [(42.0, 20)], notice=NOTICE)
        assert db.rows("SELECT event_id FROM target_deliveries") == []


def test_submitted_receipt_and_cooldown_survive_inferred_identity_upgrade(tmp_path, monkeypatch):
    notice = {**NOTICE, "policy": {"cooldown_seconds": 604800, "fields": {"price": {"minimum_absolute_change": 1}}}}
    with StateStore(tmp_path / "state.sqlite3") as db:
        with old_keys(monkeypatch):
            observe(db, [(42, 10)], notice=notice)
            old_rid, _ = observe(db, [(42, 12)], notice=notice)
        db.conn.execute("UPDATE target_deliveries SET status='submitted',attempts=2")
        db.conn.commit()
        [old] = db.rows("SELECT * FROM target_deliveries")
        latest, _ = observe(db, [(42.0, 13)], notice=notice)
        [entry] = [json.loads(r["body_json"]) for r in db.rows("SELECT body_json FROM target_deliveries WHERE status='suppressed'")]
        assert entry["run_id"] == latest and entry["suppression_reason"] == "cooldown"
        db.reset_record_stage(old_rid)
        db.track_semantic_changes(old_rid, [ExtractedRecord(PAGE, "item", {"id": 42, "price": 12})], notification=notice)
        assert db.rows("SELECT * FROM target_deliveries WHERE status='submitted'") == [old]
        assert len(db.rows("SELECT event_id FROM target_deliveries")) == 2
