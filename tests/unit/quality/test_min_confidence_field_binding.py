"""``min_confidence`` 阈值必须**按字段名**取用，不能用上一个循环残留的变量。

## 缺陷形态

``assess_record`` 里有两个 ``for name, raw_rule in fields.items()`` 循环：

* 第一个（校验 / 完整性那一支）在循环体开头绑定 ``field_name = str(name)``；
* 第二个（证据那一支）**只绑定 ``name``**，却在取置信度阈值时用了 ``field_name``
  —— 那是**上一个循环结束时留下的最后一个字段名**。

于是 ``confidence_thresholds``（由 ``_compile_confidence_thresholds`` 按字段名编译）
被当成「最后一个字段的阈值」来查表，两种错判都是静默的：

| 配置位置 | 实际行为 | 用户看到的 |
|---|---|---|
| 阈值配在**非最后**字段 | 该字段名查不到阈值 ⇒ 阈值**完全不生效** | 置信度再低也不进复核 |
| 阈值配在**最后**字段 | 这个阈值被套用到**所有**字段 | 无关字段被大面积判「置信度不足」 |

## 守卫判据

两个字段，只给**第一个**配 ``min_confidence`` 且其 confidence 远低于阈值：

1. 第一个字段**必须**产出 ``<字段1>: source confidence insufficient``；
2. 第二个字段**不得**被牵连（它没有配阈值，压根不该被查表）。

第二个用例反过来：阈值配在**最后**字段且该字段置信度达标 ⇒
第一个字段（未配阈值、置信度低）**不得**被判「置信度不足」。

★ 「不得被牵连」这类否定断言在空集合上会恒真，所以每条用例都**先断言
结构非空**（两个字段都进了 ``field_checks`` 且都有证据状态），再断言缺席。
"""

from __future__ import annotations

from omnicrawler.core.models import ExtractedRecord
from omnicrawler.quality.quality import assess_record

_SOURCE_URL = "https://example.com/item/1"


def _record(**data: object) -> ExtractedRecord:
    return ExtractedRecord(
        source_url=_SOURCE_URL, record_type="item", data=dict(data)
    )


def _supported(confidence: float) -> dict[str, object]:
    """一条「证据充分、无冲突、无归一化差异」的 trace，只带 confidence。"""
    return {"matches": 1, "source_url": _SOURCE_URL, "confidence": confidence}


def test_threshold_on_non_last_field_still_applies() -> None:
    """★ 阈值配在**第一个**字段：它必须生效，且不得牵连第二个字段。"""
    fields = {
        "title": {"min_confidence": 0.9},
        "sku": {},
    }
    record = _record(title="Widget", sku="A-1")
    record.evidence["title"] = _supported(0.1)
    record.evidence["sku"] = _supported(0.1)

    quality = assess_record(record, fields, threshold=0.0)

    # 先确认结构非空 —— 否则下面的「不得被牵连」在空集合上恒真。
    assert set(quality["field_checks"]) == {"title", "sku"}, quality["field_checks"]
    assert quality["evidence_status"] == {"title": "supported", "sku": "supported"}, quality[
        "evidence_status"
    ]

    assert "title: source confidence insufficient" in quality["evidence_issues"], (
        "配了 min_confidence 的字段置信度不达标时必须进复核；"
        f"实际 evidence_issues={quality['evidence_issues']}"
    )
    assert "sku: source confidence insufficient" not in quality["evidence_issues"], (
        "没配 min_confidence 的字段不该被查表 —— 阈值只属于配了它的那个字段；"
        f"实际 evidence_issues={quality['evidence_issues']}"
    )
    assert quality["field_checks"]["title"]["evidence_issues"] == [
        "title: source confidence insufficient"
    ], quality["field_checks"]["title"]
    assert quality["field_checks"]["sku"]["evidence_issues"] == [], quality["field_checks"]["sku"]
    assert quality["review_required"] is True


def test_threshold_on_last_field_does_not_leak_to_other_fields() -> None:
    """★ 阈值配在**最后一个**字段且它达标：其它字段不得被这个阈值误判。"""
    fields = {
        "title": {},
        "sku": {"min_confidence": 0.9},
    }
    record = _record(title="Widget", sku="A-1")
    record.evidence["title"] = _supported(0.1)
    record.evidence["sku"] = _supported(0.95)

    quality = assess_record(record, fields, threshold=0.0)

    assert set(quality["field_checks"]) == {"title", "sku"}, quality["field_checks"]
    assert quality["evidence_status"] == {"title": "supported", "sku": "supported"}, quality[
        "evidence_status"
    ]

    assert quality["evidence_issues"] == [], (
        "只有 sku 配了 min_confidence 且它达标；title 的低置信度不该被 sku 的阈值套上；"
        f"实际 evidence_issues={quality['evidence_issues']}"
    )
    assert quality["review_required"] is False, quality
