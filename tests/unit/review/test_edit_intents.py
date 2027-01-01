from __future__ import annotations

import sqlite3

import pytest

from omnicrawler.review.edit_intents import (
    DuplicateIntentError,
    EditIntentLedger,
    StaleReviewError,
)
from omnicrawler.state import StateStore


def _base():
    return {
        "r1": {"segment": "A", "delivery": "2026-01-02", "neighbor": "N1"},
        "r2": {"segment": "B", "delivery": "2026-01-05", "neighbor": "N2"},
        "r3": {"segment": "C", "delivery": "2026-01-07", "neighbor": "N3"},
    }


def test_four_intents_are_isolated_and_replay_after_reopen(tmp_path):
    path = tmp_path / "state.sqlite3"
    scopes = {"r1": "A", "r2": "B", "r3": "C"}
    with StateStore(path) as state:
        ledger = EditIntentLedger(state)
        ledger.activate("purchase", "v1", snapshot=_base())
        ledger.propose(op_id="cell-1", kind="cell", project="purchase", base_version="v1",
                       field="delivery", targets=("r2",), value="2026-02-01", actor="alice", reason="manual")
        ledger.propose(op_id="batch-1", kind="batch", project="purchase", base_version="v1",
                       field="neighbor", targets=("r1", "r2"), value="BATCH", actor="alice", reason="this edition")
        ledger.propose(op_id="cand-1", kind="candidate", project="purchase", base_version="v1",
                       field="delivery", value="2026-03-01", rule={"scope": "B", "where": {"segment": "B"}},
                       actor="alice", reason="only candidate")
        ledger.propose(op_id="rule-1", kind="rule", project="purchase", base_version="v1",
                       field="delivery", value="2026-04-01", rule={"scope": "B", "where": {"segment": "B"}},
                       actor="alice", reason="teach future B only")
        before = ledger.view("purchase", _base(), scopes)
        assert before.records["r1"].values["neighbor"] == "BATCH"
        assert before.records["r1"].values["delivery"] == "2026-01-02"
        assert before.records["r2"].values == {"segment": "B", "delivery": "2026-02-01", "neighbor": "BATCH"}
        assert before.records["r2"].manual_fields == frozenset({"delivery", "neighbor"})
        assert before.records["r3"].values == _base()["r3"]
        assert len(before.candidates) == 1 and len(before.active_rules) == 1
        extended = {**_base(), "r4": {"segment": "B", "delivery": "2026-01-09", "neighbor": "N4"}}
        assert ledger.view("purchase", extended, {**scopes, "r4": "B"}).records["r4"].values["delivery"] == "2026-04-01"
        assert ledger.snapshot_digest("purchase", _base(), scopes) == ledger.snapshot_digest("purchase", _base(), scopes)
    # Reopen a new StateStore and replay the same event log.
    with StateStore(path) as state:
        ledger = EditIntentLedger(state)
        after = ledger.view("purchase", _base(), scopes)
        assert after.version == "v1" and after.event_count == 5
        assert {k: v.values for k, v in after.records.items()} == {k: v.values for k, v in before.records.items()}
        ledger.revoke(event_id="revoke-rule", project="purchase", target_op="rule-1", actor="bob", reason="withdraw")
        without_rule = ledger.view("purchase", _base(), scopes)
        assert without_rule.records["r2"].values["delivery"] == "2026-02-01"  # manual survives rule revocation
        assert ledger.view("purchase", extended, {**scopes, "r4": "B"}).records["r4"].values["delivery"] == "2026-01-09"
        assert without_rule.records["r1"].values["neighbor"] == "BATCH"
        ledger.revoke(event_id="revoke-cell", project="purchase", target_op="cell-1", actor="bob", reason="undo")
        cursor = sqlite3.connect(path)
        assert cursor.execute("SELECT COUNT(*) FROM review_intent_events").fetchone()[0] == 7
        cursor.close()


def test_rules_on_two_scope_columns_survive_reopen_revoke_and_manual_priority(tmp_path):
    import csv

    source = tmp_path / "records.csv"
    with source.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["record_id", "region", "segment", "price", "unit"])
        writer.writerow(["r1", "north", "metal", "12", "kg"])
        writer.writerow(["r2", "south", "metal", "10", "kg"])
        writer.writerow(["r3", "north", "plastic", "8", "kg"])
    db = tmp_path / "state.sqlite3"
    with StateStore(db) as state:
        ledger = EditIntentLedger(state)
        snapshot = {"records": source.read_text(encoding="utf-8-sig")}
        ledger.activate("purchase", "v1", snapshot=snapshot)
        ledger.propose(op_id="manual-r1-price", kind="cell", project="purchase", base_version="v1",
                       field="price", targets=("r1",), value="99", actor="alice",
                       reason="manual edit")
        ledger.propose(op_id="rule-region-price", kind="rule", project="purchase", base_version="v1",
                       field="price", value="15", rule={"scope": "north", "where": {"region": "north"}},
                       actor="alice", reason="north price")
        ledger.propose(op_id="rule-segment-unit", kind="rule", project="purchase", base_version="v1",
                       field="unit", value="ton", rule={"scope": "metal", "where": {"segment": "metal"}},
                       actor="alice", reason="metal unit")
        by_segment = ledger.write_effective_csv(project="purchase", source=str(source),
                                                target=str(tmp_path / "by-segment.csv"), scope_field="segment")
        by_region = ledger.write_effective_csv(project="purchase", source=str(source),
                                               target=str(tmp_path / "by-region.csv"), scope_field="region")
        assert by_segment["digest"] == by_region["digest"]
        for name in ("by-segment.csv", "by-region.csv"):
            with (tmp_path / name).open(encoding="utf-8-sig", newline="") as stream:
                rows = {row["record_id"]: row for row in csv.DictReader(stream)}
            # r1 is both north and metal; manual price beats the region rule.
            assert rows["r1"] == {"record_id": "r1", "region": "north", "segment": "metal",
                                   "price": "99", "unit": "ton"}
            # Each rule applies wherever its own predicate matches, regardless of
            # which display scope column was used for the export.
            assert rows["r2"]["price"] == "10" and rows["r2"]["unit"] == "ton"
            assert rows["r3"]["price"] == "15" and rows["r3"]["unit"] == "kg"
    # Reopen the ledger, revoke one rule, and verify manual priority and the other rule.
    with StateStore(db) as state:
        ledger = EditIntentLedger(state)
        ledger.revoke(event_id="revoke-unit", project="purchase", target_op="rule-segment-unit",
                      actor="bob", reason="withdraw one rule")
        after = ledger.write_effective_csv(project="purchase", source=str(source),
                                           target=str(tmp_path / "after-revoke.csv"), scope_field="region")
        with (tmp_path / "after-revoke.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = {row["record_id"]: row for row in csv.DictReader(stream)}
        assert rows["r1"]["price"] == "99" and rows["r1"]["unit"] == "kg"
        assert rows["r2"]["unit"] == "kg" and rows["r3"]["price"] == "15"
        assert after["rule_fields"] == 1
def test_frozen_batch_stale_late_and_double_submit_are_rejected(tmp_path):
    with StateStore(tmp_path / "state.sqlite3") as state:
        ledger = EditIntentLedger(state)
        ledger.activate("p", "v1", snapshot={"r1": {}})
        ledger.activate("p", "v2", snapshot={"r1": {"note": "new version"}})
        with pytest.raises(StaleReviewError):
            ledger.propose(op_id="late-1", kind="cell", project="p", base_version="v1",
                           field="delivery", targets=("r1",), value="late", actor="alice")
        ledger.propose(op_id="batch-1", kind="batch", project="p", base_version="v2",
                       field="delivery", targets=("r1",), value="current", actor="alice")
        with pytest.raises(DuplicateIntentError):
            ledger.propose(op_id="batch-1", kind="batch", project="p", base_version="v2",
                           field="delivery", targets=("r1",), value="changed", actor="alice")
        later = {"r1": {"note": "new version"}, "r2": {"note": "later member"}}
        view = ledger.view("p", later)
        assert view.records["r1"].values["delivery"] == "current"
        assert "delivery" not in view.records["r2"].values  # frozen member list does not expand


def test_materialize_csv_is_a_new_file_and_matches_replay(tmp_path):
    import csv
    import hashlib

    source = tmp_path / "records.csv"
    with source.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["record_id", "segment", "delivery", "neighbor"])
        writer.writerow(["r1", "A", "2026-01-02", "N1"])
        writer.writerow(["r2", "B", "2026-01-05", "N2"])
        writer.writerow(["r3", "C", "2026-01-07", "N3"])
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    with StateStore(tmp_path / "state.sqlite3") as state:
        ledger = EditIntentLedger(state)
        ledger.activate("purchase", "v1", snapshot={"source": before})
        ledger.propose(op_id="cell", kind="cell", project="purchase", base_version="v1",
                       field="delivery", targets=("r2",), value="2026-02-01", actor="alice")
        ledger.propose(op_id="rule", kind="rule", project="purchase", base_version="v1",
                       field="neighbor", value="RULE-B", rule={"scope": "B", "where": {"segment": "B"}},
                       actor="alice")
        first = ledger.write_effective_csv(project="purchase", source=str(source),
                                           target=str(tmp_path / "effective-a.csv"))
        second = ledger.write_effective_csv(project="purchase", source=str(source),
                                            target=str(tmp_path / "effective-b.csv"))
        assert first["digest"] == second["digest"]
        with (tmp_path / "effective-a.csv").open(encoding="utf-8-sig", newline="") as stream:
            rows = {row["record_id"]: row for row in csv.DictReader(stream)}
        assert rows["r1"] == {"record_id": "r1", "segment": "A", "delivery": "2026-01-02", "neighbor": "N1"}
        assert rows["r2"] == {"record_id": "r2", "segment": "B", "delivery": "2026-02-01", "neighbor": "RULE-B"}
        assert rows["r3"] == {"record_id": "r3", "segment": "C", "delivery": "2026-01-07", "neighbor": "N3"}
        assert hashlib.sha256(source.read_bytes()).hexdigest() == before
        with pytest.raises(ValueError, match="must not overwrite"):
            ledger.write_effective_csv(project="purchase", source=str(source), target=str(source))
        with pytest.raises(ValueError, match="must not overwrite"):
            ledger.write_effective_csv(project="purchase", source=str(tmp_path / "effective-a.csv"),
                                       target=str(tmp_path / "effective-a.csv"))


def test_cell_and_batch_do_not_leak_into_new_version(tmp_path):
    with StateStore(tmp_path / "state.sqlite3") as state:
        ledger = EditIntentLedger(state)
        v1 = {"r1": {"deadline": "2026-01-02", "neighbor": "N1"},
              "r2": {"deadline": "2026-01-05", "neighbor": "N2"}}
        v2 = {"r1": {"deadline": "2026-02-02", "neighbor": "N1NEW"},
              "r2": {"deadline": "2026-02-05", "neighbor": "N2NEW"}}
        ledger.activate("p", "v1", snapshot=v1)
        ledger.propose(op_id="cell-v1", kind="cell", project="p", base_version="v1",
                       field="deadline", targets=("r1",), value="MANUAL-V1", actor="alice")
        ledger.propose(op_id="batch-v1", kind="batch", project="p", base_version="v1",
                       field="neighbor", targets=("r1", "r2"), value="BATCH-V1", actor="alice")
        assert ledger.view("p", v1).records["r1"].values["deadline"] == "MANUAL-V1"
        ledger.activate("p", "v2", snapshot=v2)
        after = ledger.view("p", v2)
        assert after.records["r1"].values == {"deadline": "2026-02-02", "neighbor": "N1NEW"}
        assert after.records["r2"].values == {"deadline": "2026-02-05", "neighbor": "N2NEW"}
        assert not after.records["r1"].manual_fields
        ledger.propose(op_id="cell-v2", kind="cell", project="p", base_version="v2",
                       field="deadline", targets=("r2",), value="MANUAL-V2", actor="bob")
        assert ledger.view("p", v2).records["r2"].values["deadline"] == "MANUAL-V2"
