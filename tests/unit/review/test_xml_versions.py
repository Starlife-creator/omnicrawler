from __future__ import annotations

import pytest

from omnicrawler.review.edit_intents import EditIntentLedger, StaleReviewError
from omnicrawler.review.xml_versions import XmlReviewWorkbench, compare_versions, read_xml_version
from omnicrawler.state import StateStore

_A = """<notice project="P-2026"><record id="S1"><deadline>2026-01-02</deadline><note>N1</note></record><record id="S2"><deadline>2026-01-05</deadline><note>N2</note></record><record id="S3"><deadline>2026-01-07</deadline><note>N3</note></record></notice>"""
_B = """<notice project="P-2026" version="v2"><record id="S1"><deadline>2026-01-02</deadline><note>N1</note></record><record id="S2"><deadline>2026-02-05</deadline><note>N2</note></record><record id="S3"><deadline>2026-01-07</deadline><note>N3</note></record></notice>"""


def test_dual_version_xml_diff_has_one_changed_label(tmp_path):
    old_path, new_path = tmp_path / "a.xml", tmp_path / "b.xml"
    old_path.write_text(_A, encoding="utf-8")
    new_path.write_text(_B, encoding="utf-8")
    old, new = read_xml_version(old_path), read_xml_version(new_path)
    diff = compare_versions(old, new)
    assert old.version != new.version and new.version == "v2"
    assert list(diff["changed"]) == [{"record_id": "S2", "field": "deadline",
                                      "old": "2026-01-05", "new": "2026-02-05"}]
    assert diff["withdrawn"] == () and diff["added"] == ()
    assert {item["record_id"] for item in diff["changed"]} == {"S2"}


def test_xml_four_intents_states_and_rule_withdrawal_keep_manual(tmp_path):
    old_path, new_path = tmp_path / "a.xml", tmp_path / "b.xml"
    old_path.write_text(_A, encoding="utf-8")
    new_path.write_text(_B, encoding="utf-8")
    with StateStore(tmp_path / "state.sqlite3") as state:
        old, new = read_xml_version(old_path), read_xml_version(new_path)
        workbench = XmlReviewWorkbench(EditIntentLedger(state), old, new)
        states = {(c.record_id, c.field): c.state for c in workbench.cells()}
        assert states[("S2", "deadline")] == "待核"
        assert states[("S1", "deadline")] == "稳定"
        workbench.propose(op_id="cell-1", kind="cell", record_id="S2", field="deadline",
                          value="2026-03-01", actor="alice")
        workbench.propose(op_id="cand-1", kind="candidate", record_id="S2", field="deadline",
                          value="CANDIDATE", actor="alice")
        workbench.propose(op_id="rule-1", kind="rule", record_id="S2", field="deadline",
                          value="RULE", actor="alice")
        cells = {c.record_id: c for c in workbench.cells() if c.field == "deadline"}
        assert cells["S2"].value == "2026-03-01" and cells["S2"].state == "人工"
        assert cells["S1"].value == "2026-01-02" and cells["S3"].value == "2026-01-07"
        old_before = (old_path.read_bytes(), new_path.read_bytes())
        exported = workbench.write_effective_xml(tmp_path / "effective.xml")
        reread = read_xml_version(tmp_path / "effective.xml")
        assert reread.by_id["S2"].values["deadline"] == "2026-03-01"
        assert reread.by_id["S1"].values["deadline"] == "2026-01-02"
        assert reread.by_id["S3"].values["deadline"] == "2026-01-07"
        assert old_before == (old_path.read_bytes(), new_path.read_bytes())
        assert exported["manual_fields"] == 1
        with pytest.raises(ValueError, match="must not overwrite"):
            workbench.write_effective_xml(new_path)
        assert len(workbench.ledger.view(workbench.project, {r.record_id: r.values for r in new.records}).candidates) == 1
        workbench.revoke(event_id="rev-rule", target_op="rule-1", actor="alice")
        cells = {c.record_id: c for c in workbench.cells() if c.field == "deadline"}
        assert cells["S2"].value == "2026-03-01" and cells["S2"].state == "人工"
    with StateStore(tmp_path / "state.sqlite3") as state:
        reopened = XmlReviewWorkbench(EditIntentLedger(state), read_xml_version(old_path), read_xml_version(new_path))
        cells = {c.record_id: c for c in reopened.cells() if c.field == "deadline"}
        assert cells["S2"].value == "2026-03-01" and cells["S2"].state == "人工"
    with StateStore(tmp_path / "state.sqlite3") as state:
        ledger = EditIntentLedger(state)
        with pytest.raises(StaleReviewError):
            ledger.propose(op_id="late", kind="cell", project=reopened.project, base_version=old.version,
                           actor="alice", field="deadline", targets=("S2",), value="late")
    # Withdrawn record is displayed as retracted with its old read-only value.
    with StateStore(tmp_path / "withdraw.sqlite3") as state:
        ledger = EditIntentLedger(state)
        without_s3 = new_path.read_text(encoding="utf-8").replace(
            "<record id=\"S3\"><deadline>2026-01-07</deadline><note>N3</note></record>", "")
        path3 = tmp_path / "c.xml"
        path3.write_text(without_s3, encoding="utf-8")
        wb = XmlReviewWorkbench(ledger, new, read_xml_version(path3))
        assert any(cell.record_id == "S3" and cell.state == "撤回" for cell in wb.cells())


def test_xml_missing_supplement_field_is_exported(tmp_path):
    old_text = _A
    new_missing = """<notice project="P-2026" version="v2"><record id="S1"><deadline>2026-01-02</deadline><note>N1</note></record><record id="S2"><deadline>2026-02-05</deadline><note>N2</note></record><record id="S3"><deadline>2026-01-07</deadline></record></notice>"""
    old_path, new_path = tmp_path / "old.xml", tmp_path / "new.xml"
    old_path.write_text(old_text, encoding="utf-8")
    new_path.write_text(new_missing, encoding="utf-8")
    with StateStore(tmp_path / "state.sqlite3") as state:
        ledger = EditIntentLedger(state)
        wb = XmlReviewWorkbench(ledger, read_xml_version(old_path), read_xml_version(new_path))
        assert next(cell for cell in wb.cells() if cell.record_id == "S3" and cell.field == "note").state == "补采"
        wb.propose(op_id="supply", kind="cell", record_id="S3", field="note", value="SUPPLIED", actor="alice")
        cell = next(cell for cell in wb.cells() if cell.record_id == "S3" and cell.field == "note")
        assert cell.value == "SUPPLIED" and cell.state == "人工"
        target = tmp_path / "supplemented.xml"
        out = wb.write_effective_xml(target)
        assert out["manual_fields"] == 1
        reread = read_xml_version(target)
        assert reread.by_id["S3"].values["note"] == "SUPPLIED"
        assert reread.by_id["S3"].values["deadline"] == "2026-01-07"
        assert old_path.read_text(encoding="utf-8") == old_text
        assert new_path.read_text(encoding="utf-8") == new_missing


def test_xml_changed_digest_stale_for_commit_and_readonly_export(tmp_path):
    old_path, new_path = tmp_path / "old.xml", tmp_path / "new.xml"
    old_path.write_text(_A, encoding="utf-8")
    new_path.write_text(_B, encoding="utf-8")
    with StateStore(tmp_path / "state.sqlite3") as state:
        ledger = EditIntentLedger(state)
        wb = XmlReviewWorkbench(ledger, read_xml_version(old_path), read_xml_version(new_path))
        wb.propose(op_id="old-edit", kind="cell", record_id="S2", field="deadline", value="OLD-DRAFT-EDIT", actor="alice")
        new_path.write_text(_B.replace("2026-02-05", "2026-04-05").replace('version="v2"', 'version="v3"'), encoding="utf-8")
        with pytest.raises(StaleReviewError):
            XmlReviewWorkbench(ledger, read_xml_version(old_path), read_xml_version(new_path), activate=False)
        with pytest.raises(StaleReviewError):
            XmlReviewWorkbench(ledger, read_xml_version(old_path), read_xml_version(new_path), activate=True)
