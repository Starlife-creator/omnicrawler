"""The single-record Markdown presentation must respect descriptor namespace boundaries."""
from copy import deepcopy

from omnicrawler.services.markdown_export import export_single_record_markdown


def test_descriptor_mapping_normalizes_display_without_unpacking_business_values():
    record = {
        "record_id": "owned-synthetic",
        "field_values": {
            "quantity": {"raw_value": "0017", "normalized_value": 0},
            "available": {"raw_value": "explicit raw false", "normalized_value": False},
            "nullable": {"raw_value": "old nullable", "normalized_value": None},
            "empty": {"raw_value": "old empty", "normalized_value": ""},
            "raw_only": {"raw_value": "historical raw-only representation"},
        },
    }
    before = deepcopy(record)
    # A business dictionary may legitimately use these same names.
    business_value = {"normalized_value": "literal", "raw_value": "0017"}
    ordinary = {"data": {"payload": business_value, "quantity": 0, "available": False}}
    legacy = {"fields": {"payload": business_value}}
    expected = {
        "card": ("### quantity\n\n**值**: 0\n", "### available\n\n**值**: False\n",
                 "### nullable\n\n**值**: null\n", "### empty\n\n**值**: \n"),
        "table": ("| quantity | 0 |", "| available | False |", "| nullable | null |", "| empty |  |"),
        "list": ("- **quantity**: 0\n", "- **available**: False\n",
                 "- **nullable**: null\n", "- **empty**: \n"),
    }
    legacy_list = [{"field_name": "nullable", "normalized_value": None, "value": "not selected"}]
    unchanged_list_null = {
        "card": "### nullable\n\n**值**: \n",
        "table": "| nullable | None |",
        "list": "- **nullable**: \n",
    }
    for style, snippets in expected.items():
        markdown = export_single_record_markdown(record, style=style)
        assert all(snippet in markdown for snippet in snippets), markdown
        assert all(raw not in markdown for raw in ("0017", "explicit raw false", "old nullable", "old empty"))
        assert "historical raw-only representation" in markdown
        for control in (ordinary, legacy):
            display = export_single_record_markdown(control, style=style)
            assert str(business_value) in display  # rendering only, no descriptor or type inference
        ordinary_display = export_single_record_markdown(ordinary, style=style)
        assert all(snippet in ordinary_display for snippet in snippets[:2])
        for namespace in ("field_values", "fields"):
            legacy_display = export_single_record_markdown({namespace: legacy_list}, style=style)
            assert unchanged_list_null[style] in legacy_display
            assert "not selected" not in legacy_display
    assert record == before

    # These are the values supplied to the existing professional review model.
    from omnicrawler.core.field_display import descriptor_display_value

    descriptor = record["field_values"]
    assert type(descriptor_display_value(descriptor["quantity"])) is int
    assert descriptor_display_value(descriptor["quantity"]) == 0
    assert descriptor_display_value(descriptor["available"]) is False
    assert descriptor_display_value(descriptor["nullable"]) is None
    assert descriptor_display_value(descriptor["empty"]) == ""
    assert descriptor_display_value(descriptor["raw_only"]) == ""
    assert descriptor_display_value({"value": "0017"}) == "0017"
