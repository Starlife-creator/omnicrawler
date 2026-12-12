import pytest

pytest.importorskip("PySide6")

from omnicrawler.gui.views.professional_review import EvidenceView


def test_missing_optional_field_is_visible_without_fabricating_a_value():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    record = {"record_id": "r1", "source_url": "https://example.org/", "data": {"title": "A"},
              "evidence": {"_quality": {"review_required": True, "missing_fields": ["date"], "missing_required": []}}}
    view = EvidenceView()
    try:
        view.show_record(record)
        app.processEvents()
        rows = {view._field_table.item(row, 0).text(): row for row in range(view._field_table.rowCount())}
        assert "date" in rows
        row = rows["date"]
        assert view._field_table.item(row, 1).text() == "未提取"
        assert view._field_table.item(row, 4).text() == "未知"
        assert "配置字段" in view._risk_details.text()
        assert record["data"] == {"title": "A"}
    finally:
        view.close()
        view.deleteLater()


def test_field_trace_requires_same_record_value_type_and_single_field_evidence():
    from omnicrawler.review.field_trace import inspect_field

    url = "https://example.org/rows"
    proof = {"source_url": url, "path": "$.a", "matches": 1, "raw_value": [True], "clean_value": [True]}
    record = {"record_id": "r", "run_id": "now", "source_url": url, "data": {"a": [True]},
              "evidence": {"a": proof, "_provenance": {"run_id": "now", "record_id": "r"}}}
    assert inspect_field(record, "a", [True]).level == "field"
    assert inspect_field(record, "a", [1]).level == "conflict"
    assert inspect_field({**record, "run_id": "old"}, "a", [True]).level == "conflict"
    assert inspect_field({**record, "record_id": "other"}, "a", [True]).level == "conflict"
    for invalid in ({"clean_value": [1]}, {"matches": True}, {"matches": 0}, {"source_url": "elsewhere"},
                    {"path": ""}, {"error": "failed"}, {"conflicts": ["a"]}):
        result = inspect_field({**record, "evidence": {"a": {**proof, **invalid}}}, "a", [True])
        assert result.level not in {"field", "history"} and not result.locator


def test_normalized_value_only_inherits_a_matching_historical_source():
    from omnicrawler.review.field_trace import inspect_field

    url = "https://example.org/rows"
    record = {"source_url": url, "data": {"n": 12}, "record_id": "r", "run_id": "now",
              "evidence": {"n": {"source_url": url, "xpath": "//b", "matches": 1,
                                 "raw_value": "12.00", "clean_value": "12.00"},
                           "_normalization": {"n": {"original": "12.00", "rule": "number"}}}}
    result = inspect_field(record, "n", 12)
    assert result.level == "history" and "//b" in result.locator
    record["evidence"]["_normalization"]["n"]["original"] = 12
    assert inspect_field(record, "n", 12).level == "conflict"
    record["evidence"] = {"item": 1}
    assert inspect_field(record, "n", 12).level == "row"
