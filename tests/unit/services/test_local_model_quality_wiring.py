"""本地模型的诚实标注：`quality_threshold` / `review_low_confidence` 必须真的接住低置信结果。

## 为什么需要这条守卫

`docs/LOCAL_MODEL_OFFLINE.md` 明确告诉用户：本地小模型在复杂 schema 上准确率明显
低于云端，**靠 `extract.quality_threshold` + `extract.review_low_confidence` 把低置信
结果拦进人工复核**。这句承诺如果只是文档里的一句话，用户就会在「本地模型跑完、
结果直接当交付」这条路上裸奔。

已有的 `tests/unit/quality/test_review_low_confidence_wiring.py` 守住的是
`assess_record` / `assess_records` **这两个纯函数**的语义 —— 它不证明
**管道真的读了配置**。而这正是本仓反复踩的形态：键声明在 `config_defaults`、
被 40+ 模板引用、函数语义也对，但**读取点缺失**（`review_low_confidence` 此前就是
零读取点）。

## 判据（行为，不是源码文本）

直接调真实的 `_PipelineExtract._stage_quality`，喂一份真实的 `extract` 配置段，
看 `omnicrawler_review_required_total` 这个指标的值：

| 配置 | 期望 |
|---|---|
| 默认（`quality_threshold` 不传） | 低分记录进复核 |
| `quality_threshold: 0.0` | 分数不再是原因 ⇒ 只有 `review_low_confidence: false` 才放行 |
| `review_low_confidence: false` | 分数这一支被关掉 ⇒ 该记录放行 |
| 缺必填字段 + `review_low_confidence: false` | **仍进复核**（数据不对 ≠ 置信度不高）|

★ 为什么读指标而不读返回值：`_stage_quality` 返回 `None`，可观测后果只有指标与
state。指标是**运行时事实**，任何把两个键从读取点摘掉、或把 `assess_records` 的
`threshold` 参数写死成默认值的改法，都会让这里的计数对不上。

★ 空集合必须判红：`records` 为空时 `review_required` 恒为 0，四条断言会全部恒真 ——
所以每条用例都先断言「确实有记录被评估」。

## 语义边界

`review_low_confidence: false` **只**关掉「分数不够」这一支。缺必填、校验错误、
证据不足一律仍进复核 —— 那是「数据不对」，不该被一个阈值开关静默放行。
"""

from __future__ import annotations

from typing import Any

import pytest

from omnicrawler.core.models import ExtractedRecord
from omnicrawler.pipeline._extract import _PipelineExtract
from omnicrawler.services.metrics import RunMetrics


class _RecordingState:
    """只记 `add_quality_stats` 的最小 state 替身（不碰真实 SQLite）。"""

    def __init__(self) -> None:
        self.field_stats: dict[str, dict[str, int]] | None = None

    def add_quality_stats(self, run_id: str, field_stats: dict[str, dict[str, int]]) -> None:
        self.field_stats = field_stats


def _stage() -> _PipelineExtract:
    """构造一个**不经过 `Pipeline.__init__`** 的提取 mixin 实例。

    `_stage_quality` 只用到 `self.metrics` 与 `self.state`；走完整 `__init__`
    要建 state 库、egress、注册表，与本判据无关且会把测试拖进共享工作区。
    """
    stage = _PipelineExtract.__new__(_PipelineExtract)
    stage.metrics = RunMetrics()
    stage.state = _RecordingState()
    return stage


def _review_required(stage: _PipelineExtract) -> int:
    for counter in stage.metrics.snapshot()["counters"]:
        if counter["name"] == "omnicrawler_review_required_total":
            return int(counter["value"])
    raise AssertionError("omnicrawler_review_required_total 没有被写入 —— 判据落空")


#: 三个字段，只有 title 必填。**只填 title** ⇒ 完整性 1/3、必填满足率 1.0，
#: 分数落在 `(0, 1)` 区间，且**没有**缺必填 ⇒ 正好落在「仅因分数进复核」这一支。
_FIELDS: dict[str, Any] = {
    "title": {"required": True},
    "price": {"required": False},
    "sku": {"required": False},
}


def _record(**data: object) -> ExtractedRecord:
    return ExtractedRecord(
        source_url="https://example.com/1", record_type="item", data=dict(data)
    )


def test_low_score_is_held_for_review_by_default() -> None:
    """★ 基线：默认配置下，低分记录必须进复核（否则后面三条都无从谈起）。"""
    stage = _stage()
    records = [_record(title="x")]
    stage._stage_quality("run-1", records, _FIELDS, {"review_policy": "contract"})

    assert stage.state.field_stats, "没有任何字段被评估 —— 判据落空"
    assert _review_required(stage) == 1, (
        "默认 review_low_confidence=True 时，低分记录必须进复核"
    )


def test_quality_threshold_is_read_from_config_not_hardcoded() -> None:
    """★ `quality_threshold` 真的被读取：0.0 与 0.99 给出不同的复核结论。"""
    lenient = _stage()
    records = [_record(title="x")]
    lenient._stage_quality(
        "run-1", records, _FIELDS, {"review_policy": "contract", "quality_threshold": 0.0}
    )
    assert _review_required(lenient) == 0, (
        "quality_threshold=0.0 时分数不再是复核原因；它若仍进复核说明阈值没被读"
    )

    strict = _stage()
    strict._stage_quality(
        "run-2", [_record(title="y")], _FIELDS, {"review_policy": "contract", "quality_threshold": 0.99}
    )
    assert _review_required(strict) == 1, "quality_threshold=0.99 时低分记录必须进复核"


def test_review_low_confidence_false_lets_low_score_through() -> None:
    """★ `review_low_confidence: false` 真的关掉「分数不够」这一支。"""
    stage = _stage()
    records = [_record(title="x")]
    stage._stage_quality(
        "run-1", records, _FIELDS,
        {"review_policy": "contract", "quality_threshold": 0.99, "review_low_confidence": False},
    )
    assert stage.state.field_stats, "没有任何字段被评估 —— 判据落空"
    assert _review_required(stage) == 0, (
        "关掉阈值开关后，一条必填齐全、无校验错的低分记录不该被拦"
    )


def test_missing_required_still_reviewed_even_with_flag_off() -> None:
    """★ 安全边界：缺必填仍然进复核 —— 那是「数据不对」，不是「置信度不高」。"""
    stage = _stage()
    records = [_record(price="1")]
    stage._stage_quality(
        "run-1", records, _FIELDS,
        {"review_policy": "contract", "quality_threshold": 0.0, "review_low_confidence": False},
    )
    assert _review_required(stage) == 1, (
        "缺必填字段绝不能因为关掉阈值开关而放行"
    )


def test_flag_read_from_config_is_not_a_constant() -> None:
    """★ 同一个 helper、同一批记录，只改配置键就改变结论 ⇒ 该键确实是读取点。

    这条与上面几条互补：上面证明「false 生效」，这条证明「不是恒真/恒假」——
    若实现把 `review_low_confidence` 写死成 `True`，本条会红。
    """
    records_on = [_record(title="x")]
    records_off = [_record(title="x")]

    on = _stage()
    on._stage_quality(
        "run-on", records_on, _FIELDS,
        {"review_policy": "contract", "quality_threshold": 0.99, "review_low_confidence": True},
    )
    off = _stage()
    off._stage_quality(
        "run-off", records_off, _FIELDS,
        {"review_policy": "contract", "quality_threshold": 0.99, "review_low_confidence": False},
    )

    assert _review_required(on) == 1
    assert _review_required(off) == 0
    assert records_on[0].evidence["_quality"]["review_required"] is True
    assert records_off[0].evidence["_quality"]["review_required"] is False


def test_extract_config_keys_are_declared_in_defaults() -> None:
    """两个键必须在 `DEFAULTS["extract"]` 里 —— 否则用户配置会被判为未知字段。"""
    from omnicrawler.core.config import DEFAULTS

    extract = DEFAULTS["extract"]
    assert "quality_threshold" in extract
    assert "review_low_confidence" in extract
    assert isinstance(extract["review_low_confidence"], bool)


@pytest.mark.parametrize("threshold", [0.0, 0.5, 0.99])
def test_threshold_is_not_ignored_for_any_value(threshold: float) -> None:
    """★ 阈值不是「只要非默认就忽略」：0.0 与 0.99 的结论必须不同。"""
    stage = _stage()
    records = [_record(title="x")]
    stage._stage_quality(
        "run-1", records, _FIELDS, {"review_policy": "contract", "quality_threshold": threshold}
    )
    score = float(records[0].evidence["_quality"]["score"])
    expected = 1 if score < threshold else 0
    assert _review_required(stage) == expected, (
        f"threshold={threshold} score={score} ⇒ 期望复核数 {expected}"
    )
