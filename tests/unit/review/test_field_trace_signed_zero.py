"""Signed float zero must not certify an exact field trace for its opposite sign."""
from omnicrawler.review.field_trace import inspect_field


def test_signed_float_zero_is_not_exact_field_evidence() -> None:
    source = "https://fixture.invalid/input"
    negative = {"values": [-0.0]}
    positive = {"values": [0.0]}
    record = {
        "run_id": "owned-run",
        "record_id": "owned-record",
        "source_url": source,
        "data": {"amount": negative, "absent_control": None},
        "evidence": {"amount": {
            "source_url": source, "matches": 1, "path": "$.amount",
            "raw_value": negative, "clean_value": negative,
        }},
    }

    assert inspect_field(record, "amount", {"values": [-0.0]}).level == "field"
    assert inspect_field(record, "amount", {"values": [False]}).level == "conflict"
    assert inspect_field(record, "absent_control", None).level == "row"
    assert inspect_field(record, "not_in_data", None).level == "missing"
    assert inspect_field(record, "amount", positive).level == "conflict", "different signed zero"
