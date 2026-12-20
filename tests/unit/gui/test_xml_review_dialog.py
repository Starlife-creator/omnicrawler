from __future__ import annotations

from pathlib import Path

import pytest

from omnicrawler.gui.core.state_query_service import commit_xml_review_intent
from omnicrawler.state import StateStore

_OLD = """<notice project="P-1"><record id="S1"><deadline>2026-01-02</deadline><note>N1</note></record><record id="S2"><deadline>2026-01-05</deadline><note>N2</note></record><record id="S3"><deadline>2026-01-07</deadline><note>N3</note></record></notice>"""
_NEW = """<notice project="P-1" version="v2"><record id="S1"><deadline>2026-01-02</deadline><note>N1</note></record><record id="S2"><deadline>2026-02-05</deadline><note>N2</note></record><record id="S3"><deadline>2026-01-07</deadline><note>N3</note></record></notice>"""


def _files(tmp_path: Path):
    old, new = tmp_path / "old.xml", tmp_path / "new.xml"
    old.write_text(_OLD, encoding="utf-8")
    new.write_text(_NEW, encoding="utf-8")
    db = tmp_path / "state.sqlite3"
    with StateStore(db) as state:
        state.start_run("purchase", "task.json")
    return db, old, new


def _row(dialog, record: str, field: str) -> int:
    for row in range(dialog.table.rowCount()):
        if dialog.table.item(row, 0).text() == record and dialog.table.item(row, 1).text() == field:
            return row
    raise AssertionError((record, field))


def test_xml_review_dialog_states_four_intents_rule_revoke_and_stale(tmp_path, qapp, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    from omnicrawler.gui.views.xml_review import XmlReviewDialog
    from omnicrawler.review.xml_versions import read_xml_version

    db, old, new = _files(tmp_path)
    before_old, before_new = old.read_bytes(), new.read_bytes()
    dialog = XmlReviewDialog(None, db, old, new)
    row = _row(dialog, "S2", "deadline")
    assert dialog.table.item(row, 3).text() == "待核"
    dialog.table.setCurrentCell(row, 1)
    dialog.intent.setCurrentIndex(dialog.intent.findData("candidate"))
    dialog.value.setText("2026-09-01")
    dialog.apply.click()
    assert dialog.table.item(_row(dialog, "S2", "deadline"), 3).text() == "待核"
    dialog.intent.setCurrentIndex(dialog.intent.findData("cell"))
    dialog.value.setText("2026-03-01")
    dialog.apply.click()
    row = _row(dialog, "S2", "deadline")
    assert dialog.table.item(row, 2).text() == "2026-03-01"
    assert dialog.table.item(row, 3).text() == "人工"
    # Double click-style resubmission of the same visible intent is inert.
    dialog._apply()
    # A rule over the selected record is visible and can be revoked without losing manual.
    row1 = _row(dialog, "S1", "note")
    dialog.table.setCurrentCell(row1, 1)
    dialog.intent.setCurrentIndex(dialog.intent.findData("rule"))
    dialog.value.setText("RULE-N1")
    dialog.apply.click()
    assert dialog.table.item(_row(dialog, "S1", "note"), 3).text() == "规则"
    assert dialog.table.item(_row(dialog, "S2", "deadline"), 3).text() == "人工"
    rule_index = next(i for i in range(dialog.revocable.count())
                      if "rule" in dialog.revocable.itemText(i))
    dialog.revocable.setCurrentIndex(rule_index)
    dialog.revoke.click()
    assert dialog.table.item(_row(dialog, "S1", "note"), 3).text() == "稳定"
    assert dialog.table.item(_row(dialog, "S2", "deadline"), 2).text() == "2026-03-01"
    # A legitimate retry after withdraw is not swallowed by the double-click guard.
    dialog.table.setCurrentCell(_row(dialog, "S1", "note"), 1)
    dialog.intent.setCurrentIndex(dialog.intent.findData("rule"))
    dialog.value.setText("RULE-N1")
    dialog.apply.click()
    assert dialog.table.item(_row(dialog, "S1", "note"), 3).text() == "规则"
    assert old.read_bytes() == before_old and new.read_bytes() == before_new
    exported = tmp_path / "effective.xml"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(exported), "XML (*.xml)"))
    dialog.export.click()
    assert exported.is_file() and read_xml_version(exported).by_id["S2"].values["deadline"] == "2026-03-01"
    assert old.read_bytes() == before_old and new.read_bytes() == before_new
    # An already-open dialog becomes stale when XML bytes change before submit.
    stale = XmlReviewDialog(None, db, old, new)
    stale.table.setCurrentCell(_row(stale, "S3", "deadline"), 1)
    stale.value.setText("LATE")
    new.write_text(_NEW.replace("2026-01-07", "2026-01-08"), encoding="utf-8")
    stale.apply.click()
    assert "StaleReviewError" in stale.status.text()
    stale.reload()
    assert "StaleReviewError" in stale.status.text()
    blocked = tmp_path / "must-not-export.xml"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(blocked), "XML (*.xml)"))
    stale.export.click()
    assert "StaleReviewError" in stale.status.text()
    assert not blocked.exists()
    from omnicrawler.review.edit_intents import StaleReviewError
    with pytest.raises(StaleReviewError):
        commit_xml_review_intent(db, old, new, action="propose", kind="candidate",
                                 record_id="S3", field="deadline", value="probe")


def test_xml_review_dialog_frozen_batch_only_selected_rows(tmp_path, qapp):
    from PySide6.QtWidgets import QTableWidgetSelectionRange

    from omnicrawler.gui.views.xml_review import XmlReviewDialog

    db, old, new = _files(tmp_path)
    dialog = XmlReviewDialog(None, db, old, new)
    first = _row(dialog, "S1", "deadline")
    last = _row(dialog, "S3", "deadline")
    dialog.table.setCurrentCell(first, 1)
    dialog.table.setRangeSelected(QTableWidgetSelectionRange(first, 0, first, 4), True)
    dialog.table.setRangeSelected(QTableWidgetSelectionRange(last, 0, last, 4), True)
    dialog.intent.setCurrentIndex(dialog.intent.findData("batch"))
    dialog.value.setText("2026-06-01")
    dialog.apply.click()
    assert dialog.table.item(_row(dialog, "S1", "deadline"), 2).text() == "2026-06-01"
    assert dialog.table.item(_row(dialog, "S1", "deadline"), 3).text() == "人工"
    assert dialog.table.item(_row(dialog, "S3", "deadline"), 2).text() == "2026-06-01"
    assert dialog.table.item(_row(dialog, "S3", "deadline"), 3).text() == "人工"
    # Frozen members did not include the unselected S2 row.
    assert dialog.table.item(_row(dialog, "S2", "deadline"), 2).text() == "2026-02-05"
    assert dialog.table.item(_row(dialog, "S2", "deadline"), 3).text() == "待核"
