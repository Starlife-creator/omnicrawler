"""Signed-plugin behavior is tested separately; these tests use actual SQLite receipts and files."""
import json
from pathlib import Path

import pytest

from omnicrawler.pipeline.export_receipts import capture_export_receipts
from omnicrawler.pipeline.primary_delivery_custody import prepare_deferred_primary
from omnicrawler.quality.delivery_privacy import DeliveryPrivacy
from omnicrawler.state import StateStore


def _delivery(state, workspace, dest, run, value, *, extra_file=False):
    dest.mkdir(exist_ok=True, parents=True)
    (dest / "records.csv").write_text("value\n" + value + "\n", encoding="utf-8", newline="\n")
    files = {"csv": str(dest / "records.csv")}
    if extra_file:
        (dest / "extra.csv").write_text(value, encoding="utf-8")
        files["extra"] = str(dest / "extra.csv")
    summary = {"files": files, "records": 1, "run_id": run}
    (dest / "summary.json").write_text(json.dumps(summary), encoding="utf-8")
    files["summary"] = str(dest / "summary.json")
    key = f"{run}:export:default"
    assert state.begin_export(run, "default", key)
    state.finish_export(key, summary, input_fingerprint="fixture", output_receipts=capture_export_receipts(workspace, summary))
    return summary


def _finish(state, run, delivery, *, status="succeeded"):
    key = f"{run}:export:fixture"
    assert state.begin_export(run, "fixture", key)
    state.finish_export(key, {})
    state.finish_run(run, status, {"export": {**delivery, "delivery_outcome": {"status": status, "primary": "default",
        "exporters": {"default": {"status":"succeeded", "required":True},
                      "fixture":{"status":"succeeded", "required":True}}}}})


def _first(state, workspace):
    run = state.start_run("fixture", "offline.json")
    result = _delivery(state, workspace, workspace/"output", run, "previous")
    _finish(state, run, result)
    return run


def test_required_failure_never_replaces_previous_and_success_promotes_independent_copies(tmp_path):
    with StateStore(tmp_path/"state.sqlite3") as state:
        old = _first(state, tmp_path)
        run = state.start_run("fixture", "offline.json")
        guard = prepare_deferred_primary(tmp_path, state, run, DeliveryPrivacy())
        assert guard is not None and guard.previous_run_id == old
        original = (guard.output/"records.csv").read_bytes()
        result = _delivery(state, tmp_path, guard.destination, run, "new")
        resumed = prepare_deferred_primary(tmp_path, state, run, DeliveryPrivacy())
        forced = prepare_deferred_primary(tmp_path, state, run, DeliveryPrivacy(), force=True)
        assert resumed is not None and resumed.destination == guard.destination
        assert forced is not None and forced.destination != guard.destination
        # This is the terminal state on required failure: old canonical, real new products in the run receipt.
        assert (guard.output/"records.csv").read_bytes() == original
        assert Path(state.export_commit(f"{run}:export:default")["result"]["files"]["csv"]).read_bytes() == b"value\nnew\n"
        assert guard.promote(state, result) == []
        assert (guard.output/"records.csv").read_bytes() == (guard.destination/"records.csv").read_bytes()
        _finish(state, run, result)
        # A second successful staged run can itself be the verified baseline of another generation.
        later = state.start_run("fixture", "offline.json")
        assert prepare_deferred_primary(tmp_path, state, later, DeliveryPrivacy()).previous_run_id == run
        (guard.output/"records.csv").write_bytes(b"manual edit")
        assert (guard.destination/"records.csv").read_bytes() == b"value\nnew\n"


@pytest.mark.parametrize("changed", ["prior", "new", "unreceipted-extra"])
def test_competing_write_never_replaced_and_new_evidence_remains(tmp_path, changed):
    with StateStore(tmp_path/"state.sqlite3") as state:
        _first(state, tmp_path)
        run = state.start_run("fixture", "offline.json")
        guard = prepare_deferred_primary(tmp_path, state, run, DeliveryPrivacy())
        assert guard
        result = _delivery(state, tmp_path, guard.destination, run, "new", extra_file=changed == "unreceipted-extra")
        if changed == "unreceipted-extra":
            target = guard.output / "extra.csv"
        else:
            target = (guard.output if changed == "prior" else guard.destination) / "records.csv"
        target.write_bytes(b"independent edit")
        with pytest.raises(ValueError):
            guard.promote(state, result)
        assert target.read_bytes() == b"independent edit"
        assert json.loads((guard.output/"summary.json").read_bytes())["run_id"] == guard.previous_run_id


def test_no_capture_for_first_unverified_same_run_or_changed_privacy(tmp_path):
    with StateStore(tmp_path/"state.sqlite3") as state:
        first = state.start_run("fixture", "offline.json")
        assert prepare_deferred_primary(tmp_path, state, first, DeliveryPrivacy()) is None
        old = _first(state, tmp_path)
        assert prepare_deferred_primary(tmp_path, state, old, DeliveryPrivacy()) is None
        assert prepare_deferred_primary(tmp_path, state, first, DeliveryPrivacy(enabled=True)) is None
        (tmp_path/"output/records.csv").write_bytes(b"not the receipted delivery")
        assert prepare_deferred_primary(tmp_path, state, first, DeliveryPrivacy()) is None
        assert not (tmp_path/"output/delivery-attempts").exists()
