import json

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.gui.views.professional_review import EvidenceView
from omnicrawler.gui.views.reprocess_review import ReprocessReviewDialog
from omnicrawler.state import StateStore


@pytest.fixture
def pending_review(tmp_path):
    database = tmp_path / "state.sqlite3"
    with StateStore(database) as state:
        run = state.start_run("review", "config.yaml")
        request = CrawlRequest("https://example.org/")
        state.save_records(run, request, [ExtractedRecord(request.url, "item", {"name": "old", "removed": 0})])
        record_id = state.rows("SELECT record_id FROM records")[0]["record_id"]
        state.edit_record(record_id, "name", "manual")
        state.preserve_reprocess_candidate(run, FetchResult(request, request.url, 200, {}, b"html", 0), [
            ExtractedRecord(request.url, "item", {"name": "wrong"}),
            ExtractedRecord(request.url, "item", {"name": "correct", "amount": None}, {"name": {"source": "quote"}}),
        ])
    return database, record_id


def test_user_selects_reordered_candidate_and_confirms_difference(tmp_path, qapp, pending_review):
    database, record_id = pending_review
    dialog = ReprocessReviewDialog(database, record_id)
    dialog.show()
    qapp.processEvents()
    assert not dialog.accept_candidate.isEnabled()
    dialog.candidates.setCurrentIndex(2)
    dialog.reason.setText("Confirmed corresponding source")
    assert dialog.accept_candidate.isEnabled()
    assert "quote" in dialog.evidence.toPlainText()
    names = [dialog.differences.item(row, 0).text() for row in range(dialog.differences.rowCount())]
    assert dialog.differences.item(names.index("amount"), 2).text() == "null"
    assert dialog.differences.item(names.index("removed"), 2).text() != "null"
    QTest.mouseClick(dialog.accept_candidate, Qt.MouseButton.LeftButton)
    assert dialog.result_record["data"] == {"name": "correct", "amount": None}
    view = EvidenceView(workspace=tmp_path)
    view.show_record(dialog.result_record)
    assert view._field_table.rowCount() == 2
    assert all(view._field_table.item(row, 4).text() != "100%" for row in range(2))
    assert view._risk_badge.text() != "0"
    assert "复核" in view._risk_details.text()
    view.show_record({"record_id": record_id, "data": {"name": "not assessed"}, "evidence": {}})
    assert view._risk_badge.text() != "0" and "评估" in view._risk_details.text()
    view.clear()
    assert not view._reprocess_btn.isEnabled()
    view.close()
    view.deleteLater()
    with StateStore(database) as state:
        assert json.loads(state.rows("SELECT data_json FROM records")[0]["data_json"]) == dialog.result_record["data"]
    dialog.close()
    dialog.deleteLater()
    qapp.processEvents()


@pytest.mark.parametrize(("reject", "activation_key"), [
    (False, Qt.Key.Key_Return), (True, Qt.Key.Key_Enter), (True, Qt.Key.Key_Space),
])
def test_keyboard_decision_requires_focus_on_chosen_button(qapp, pending_review, reject, activation_key):
    database, record_id = pending_review
    dialog = ReprocessReviewDialog(database, record_id)
    dialog.show()
    assert QTest.qWaitForWindowActive(dialog)
    dialog.candidates.setCurrentIndex(2)
    dialog.reason.setFocus()
    assert qapp.focusWidget() == dialog.reason
    QTest.keyClicks(dialog.reason, "Source verified")
    for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
        QTest.keyClick(dialog.reason, key)
        assert dialog.isVisible() and dialog.reason.hasFocus()
        assert dialog.reason.text() == "Source verified" and dialog.result_record is None
    with StateStore(database) as state:
        assert json.loads(state.rows("SELECT data_json FROM records")[0]["data_json"]) == {"name": "manual", "removed": 0}
        assert not state.rows("SELECT * FROM audit_events WHERE action='reprocess_review'")

    QTest.keyClick(dialog.reason, Qt.Key.Key_Tab)
    assert dialog.accept_candidate.hasFocus()
    if reject:
        QTest.keyClick(dialog.accept_candidate, Qt.Key.Key_Tab)
    button = dialog.reject_candidate if reject else dialog.accept_candidate
    assert button.hasFocus()
    QTest.keyClick(button, activation_key)
    assert not dialog.isVisible()
    with StateStore(database) as state:
        expected = {"name": "manual", "removed": 0} if reject else {"name": "correct", "amount": None}
        assert json.loads(state.rows("SELECT data_json FROM records")[0]["data_json"]) == expected
        (event,) = state.rows("SELECT details_json FROM audit_events WHERE action='reprocess_review'")
        decision = json.loads(event["details_json"])
        assert decision["decision"] == ("rejected" if reject else "accepted")
        assert decision["reason"] == "Source verified"
