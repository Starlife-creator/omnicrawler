from copy import deepcopy

from omnicrawler.review.companion_field_display import inspect_display_field
from omnicrawler.review.field_trace import FieldTrace, inspect_field


def test_explicit_companion_values_are_displayable_without_field_authority():
    values = {"zero": 0, "off": False, "null_label": None, "empty": ""}
    record = {
        "data": {"title": "Owned example"},
        "field_values": {name: {"normalized_value": value, "raw_value": "opaque fixture note"}
                         for name, value in values.items()},
        "evidence": {name: {"matches": 1, "source_url": "https://owned.invalid/", "selector": "#not-verified",
                            "raw_value": "opaque fixture note", "clean_value": value}
                     for name, value in values.items()},
    }
    snapshot = deepcopy(record)
    assert all(inspect_field(record, name, value).level == "missing" for name, value in values.items())
    assert [inspect_display_field(record, name, value) for name, value in values.items()] == [FieldTrace("row")] * 4
    assert inspect_display_field(record, "off", 0) == FieldTrace("missing")
    assert record == snapshot


def test_canonical_conflicts_and_legacy_missing_are_not_promoted():
    companion = {"reviewed": {"normalized_value": False, "raw_value": "inert fixture"}}
    record = {"data": {"other": None}, "field_values": companion}
    assert inspect_display_field(record, "other", None) == FieldTrace("row")
    assert inspect_display_field(record, "absent", None) == FieldTrace("missing")
    assert inspect_display_field({**record, "data": {"reviewed": 0}}, "reviewed", False) == FieldTrace("conflict")
    assert inspect_display_field({**record, "field_values": [{"field_name": "reviewed", **companion["reviewed"]}]},
                                 "reviewed", False) == FieldTrace("missing")
    assert inspect_display_field({**record, "field_values": {"reviewed": {"raw_value": "inert fixture"}}},
                                 "reviewed", "") == FieldTrace("missing")
    assert inspect_display_field({**record, "fields": companion, "field_values": {}},
                                 "reviewed", False) == FieldTrace("missing")
    assert inspect_display_field({**record, "evidence": {"_quality": {"missing_fields": ["reviewed"]}}},
                                 "reviewed", False) == FieldTrace("missing")
    assessment = {"_quality": {"field_checks": {"reviewed": {"evidence": "conflict"}}}}
    assert inspect_display_field({**record, "evidence": assessment}, "reviewed", False) == FieldTrace("missing")
    assessment["_quality"]["field_checks"] = {"unrelated": {"evidence": "conflict"}}
    assert inspect_display_field({**record, "evidence": assessment}, "reviewed", False) == FieldTrace("row")


def test_companion_uses_effective_required_omission():
    record = {"data": {"title": "Owned ordinary value"}, "missing_required": ["reviewed"],
              "field_values": {"reviewed": {"normalized_value": False}}}
    assert inspect_display_field(record, "reviewed", False) == FieldTrace("missing")
    assert inspect_display_field({**record, "evidence": {"_quality": "not a mapping"}},
                                 "reviewed", False) == FieldTrace("missing")
    assert inspect_display_field({**record, "evidence": {"_quality": {"missing_required": []}}},
                                 "reviewed", False) == FieldTrace("row")
