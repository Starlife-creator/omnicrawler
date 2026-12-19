from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import pytest

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication

from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.gui.views.professional_review import EvidenceView
from omnicrawler.state import StateStore


def test_evidence_view_confirm_and_ignore_review_queue_actions(tmp_path):
    app = QApplication.instance() or QApplication([])
    with StateStore(tmp_path / "state.sqlite3") as state:
        run_id = state.start_run("review-gui", "project.yaml")
        request = CrawlRequest("https://example.org/item")
        rec = ExtractedRecord(request.url, "item", {"id": "fixture-002", "label": "unchanged"},
                              {"_quality": {"review_required": True, "missing_required": ["amount"]}})
        state.save_records(run_id, request, [rec])
        rid = state.review_queue(run_id)[0]["record_id"]
        raw = state.rows("SELECT record_id,run_id,source_url,data_json,evidence_json FROM records")[0]
    record = {"record_id": raw["record_id"], "run_id": raw["run_id"], "source_url": raw["source_url"],
              "data": json.loads(raw["data_json"]), "evidence": json.loads(raw["evidence_json"])}
    view = EvidenceView(workspace=tmp_path)
    try:
        view.show_record(record)
        app.processEvents()
        assert view._confirm_review_btn.isEnabled() and view._ignore_review_btn.isEnabled()
        view._resolve_review("confirmed")
        app.processEvents()
        assert not view._confirm_review_btn.isEnabled() and not view._ignore_review_btn.isEnabled()
        with StateStore(tmp_path / "state.sqlite3") as state:
            assert state.review_queue() == []
            saved = json.loads(state.rows("SELECT evidence_json FROM records WHERE record_id=?", (rid,))[0]["evidence_json"])
            assert saved["_quality"]["review_required"] is True
            assert saved["_review"]["resolution"]["decision"] == "confirmed"
            assert state.rows("SELECT count(*) AS n FROM audit_events WHERE action='review_queue_resolution'")[0]["n"] == 1
    finally:
        view.close()
        app.processEvents()
