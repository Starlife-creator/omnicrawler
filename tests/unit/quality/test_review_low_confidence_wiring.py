"""``extract.review_low_confidence`` 必须真的控制「低分是否自动进复核」。

## 接线前的状态

这个键在 ``config_defaults`` 里声明、被 **40+ 个模板**引用
（``extract: {..., review_low_confidence: true}``），
而 ``assess_record`` 里「分数低于阈值就进复核」那一支是**无条件**生效的：

```python
"review_required": bool(missing or errors or evidence_issues or score < threshold
                        or (review_policy == "recall" and missing_fields))
```

⇒ 把它设成 ``false`` 不会有任何效果。用户以为自己关掉了低分复核，
实际每一条低分记录照样被拦下来。

## 语义边界（刻意保守）

``false`` **只**关掉「分数不够」这一支。三条硬原因仍然一律进复核：

| 原因 | 关掉开关后 |
|---|---|
| 缺必填字段 | **仍进复核** |
| 校验错误 | **仍进复核** |
| 证据不足 | **仍进复核** |
| 分数低于阈值 | 按开关 |

那三条是「数据不对」，不是「置信度不高」—— 不该被一个阈值开关静默放行。
"""

from __future__ import annotations

from omnicrawler.core.models import ExtractedRecord
from omnicrawler.quality.quality import assess_record, assess_records

#: 三个字段，只有 title 必填。只填 title ⇒ 完整性 1/3，分数低于 0.99，
#: 但**没有**缺必填 ⇒ 正好落在「仅因分数进复核」这一支上。
_FIELDS = {
    "title": {"required": True},
    "price": {"required": False},
    "sku": {"required": False},
}


def _record(**data: object) -> ExtractedRecord:
    return ExtractedRecord(
        source_url="https://example.com/1", record_type="item", data=dict(data)
    )


def test_low_score_goes_to_review_by_default() -> None:
    """默认 True：低分记录进复核（既有行为）。"""
    quality = assess_record(_record(title="x"), _FIELDS, threshold=0.99)
    assert quality["score"] < 0.99, quality
    assert quality["review_required"] is True


def test_disabling_flag_lets_low_score_through() -> None:
    """★ 核心判据：``false`` 时低分记录**不再**因分数进复核。"""
    quality = assess_record(_record(title="x"), _FIELDS, threshold=0.99, review_low_confidence=False)
    assert quality["score"] < 0.99, quality
    assert quality["review_required"] is False, (
        "关掉阈值开关后，一条必填齐全、无校验错的低分记录不该被拦"
    )


def test_disabling_flag_does_not_let_missing_fields_through() -> None:
    """★ 安全边界：缺必填仍然进复核 —— 那是「数据不对」，不是「置信度不高」。"""
    quality = assess_record(
        _record(price="1"), _FIELDS, threshold=0.0, review_low_confidence=False
    )
    assert quality["review_required"] is True, "缺必填字段绝不能因为关掉阈值开关而放行"


def test_batch_path_honours_the_flag() -> None:
    """批量入口也要透传（否则单条路径修对了、实际运行走的却是批量路径）。"""
    records = [_record(title="x"), _record(title="y")]
    summary = assess_records(records, _FIELDS, threshold=0.99, review_low_confidence=False)
    assert summary["review_required"] == 0, summary
