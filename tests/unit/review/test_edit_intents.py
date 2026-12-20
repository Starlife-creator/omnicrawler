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
