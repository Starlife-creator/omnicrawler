"""The host consumes the verified workbench review flag, not its confidence."""

import sqlite3
from contextlib import closing

import pytest

from omnicrawler.pipeline_ops.pdf_records import _InvalidDocumentError, _read_doc, _transform_projection
from omnicrawler.quality.output_metrics import record_quality_counts


def _record(review):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        connection.executescript("""
            CREATE TABLE documents(doc_id,sha256,status,page_count);
            CREATE TABLE records(record_id,doc_id,record_index,review_status,validation_status);
            CREATE TABLE field_values(record_id,field_name,raw_value,normalized_value,page_no);
            INSERT INTO documents VALUES('hash','hash','extracted',2);
            INSERT INTO field_values VALUES('invoice','amount','427.00','427.00',1);
        """)
        connection.execute(
            "INSERT INTO records VALUES('invoice','hash',1,?,'valid')", (review,),
        )
        rows, gaps = _read_doc(connection, "hash", "documents", "urn:fixture", "fingerprint", False)
    assert not gaps
    row, = rows
    return row


@pytest.mark.parametrize("status", ("needs_review", "auto_accepted", "human_accepted", "unknown", None))
def test_native_document_review_does_not_manufacture_host_acceptance(status):
    row = _record(status)
    assert row.data["review_status"] == status
    assert row.data["field_pages"] == row.evidence["field_pages"] == {"amount": 1}
    assert row.evidence["pdf_sha256"] == "hash"
    counts = record_quality_counts([row.evidence])
    assert counts["valid"] == 0
    if status == "needs_review":
        assert counts["review"] == 1
        assert row.evidence["_quality"] == {
            "review_required": True,
            "reason": "workbench_needs_review",
            "validation_errors": [],
            "missing_required": [],
        }
    else:
        assert counts["unassessed"] == 1
        assert "_quality" not in row.evidence


@pytest.mark.parametrize("kind", ("flip-status", "remove-hold", "inject-valid"))
def test_transformer_cannot_change_pdf_document_review_custody(kind):
    row = _record("auto_accepted" if kind == "inject-valid" else "needs_review")

    def transform(projection):
        if kind == "flip-status":
            projection.data["review_status"] = "auto_accepted"
        elif kind == "remove-hold":
            projection.evidence.pop("_quality", None)
        else:
            projection.evidence["_quality"] = {
                "review_required": False, "validation_errors": [], "missing_required": [],
            }
        return projection

    with pytest.raises(_InvalidDocumentError, match="projection_lineage_changed"):
        _transform_projection(row, "test-slot", transform)


def test_projected_rows_detach_from_reused_callback_payloads():
    from dataclasses import replace

    first = _record("needs_review")
    second = _record("auto_accepted")
    second.data["workbench_record_id"] = second.evidence["workbench_record_id"] = "invoice-2"
    shared_data = {}
    shared_evidence = {}

    def transform(projection):
        shared_data.clear()
        shared_data.update(projection.data)
        shared_data["review_note"] = ["visible business note", projection.data["workbench_record_id"]]
        shared_evidence.clear()
        shared_evidence.update(projection.evidence)
        return replace(projection, data=shared_data, evidence=shared_evidence)

    accepted_first = _transform_projection(first, "slot-1", transform)
    accepted_second = _transform_projection(second, "slot-2", transform)
    shared_data["fields"]["amount"] = "724.00"
    shared_data["review_note"][0] = "later callback edit"
    shared_evidence["field_pages"]["amount"] = 2

    assert accepted_first.data["workbench_record_id"] == "invoice"
    assert accepted_second.data["workbench_record_id"] == "invoice-2"
    assert accepted_first.data["pdf_record_key"] == "slot-1"
    assert accepted_second.data["pdf_record_key"] == "slot-2"
    assert accepted_first.data["fields"]["amount"] == accepted_second.data["fields"]["amount"] == "427.00"
    assert accepted_first.data["review_note"] == ["visible business note", "invoice"]
    assert accepted_second.data["review_note"] == ["visible business note", "invoice-2"]
    assert accepted_first.evidence["field_pages"] == accepted_second.evidence["field_pages"] == {"amount": 1}
    assert record_quality_counts([accepted_first.evidence])["review"] == 1
    assert record_quality_counts([accepted_second.evidence])["unassessed"] == 1
