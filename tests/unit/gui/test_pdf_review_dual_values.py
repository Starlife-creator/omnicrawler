from __future__ import annotations

from omnicrawler.core.field_display import descriptor_display_value
from omnicrawler.gui.views.professional_review import _build_review_item


def test_pdf_field_values_reach_gui_with_normalized_raw_and_page() -> None:
    record = {
        "record_id": "r1",
        "source_url": "https://example.test/a.pdf",
        "data": {
            "field_values": {
                "budget": {"normalized": "4900000", "raw": "490万元", "unit": "元", "extraction_method": "content_rule"},
                "title": {"normalized": "中小企业声明函", "raw": "中 小 企业 声明 函", "extraction_method": "content_rule"},
            },
            "field_pages": {"budget": 3, "title": 33},
            "field_regions": {"budget": {"page_no": 3, "status": "matched", "boxes": [[1, 2, 3, 4]]}},
        },
    }
    item = _build_review_item(record)
    assert [field.name for field in item.fields] == ["budget", "title"]
    fields = {field.name: field for field in item.fields}
    assert fields["budget"].value == "4900000"
    assert "原始值: 490万元" in fields["budget"].evidence
    assert fields["budget"].page == 3
    assert fields["title"].value == "中小企业声明函"
    assert "原始值: 中 小 企业 声明 函" in fields["title"].evidence
    assert fields["title"].page == 33


def test_descriptor_display_accepts_pdf_normalized_but_keeps_raw_only_empty() -> None:
    assert descriptor_display_value({"normalized": "4900000", "raw": "490万元"}) == "4900000"
    value = descriptor_display_value({"normalized": None, "raw": "x"})
    assert value is None
    assert descriptor_display_value({"normalized_value": False, "normalized": "ignored"}) is False
    assert descriptor_display_value({"raw_value": "only"}) == ""
