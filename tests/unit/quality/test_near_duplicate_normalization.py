from __future__ import annotations

from omnicrawler.core.models import ExtractedRecord
from omnicrawler.quality.data_intelligence import enrich_records


class _Cfg:
    def section(self, name):
        if name == "data_quality":
            return {"near_duplicate_fields": ["text"], "near_duplicate_hamming": 3, "near_duplicate_max_records": 100}
        return {}

    def resolve(self, path):
        return path


def test_near_duplicate_ignores_timestamp_and_reprint_prefix_but_keeps_price():
    base = ("招标公告 项目名称 城市轨道交通工程 第一标段 投标截止时间 2026年12月30日 "
            "招标人 某市建设集团 联系电话 12345678 资质要求 市政公用工程施工总承包一级 "
            "招标范围 车站土建及附属工程 工期 900日历天 质量标准 合格")
    texts = [
        base,
        base + " 发布时间 2026-12-24 09:00:00",
        "转载：" + base,
        base + " 控制价 1000000 元",
        base + " 控制价 2000000 元",
    ]
    records = [ExtractedRecord(f"https://e.test/{i}", "page", {"text": t}, {}) for i, t in enumerate(texts)]
    report = enrich_records(records, _Cfg())
    flags = [bool((r.evidence.get("_quality") or {}).get("near_duplicate")) for r in records]
    assert report["near_duplicates"] == 2
    assert flags == [False, True, True, False, False]

def test_near_duplicate_keeps_same_template_different_price_distinct():
    base = ("中标结果公告 项目名称 学校空调采购 中标供应商 某机电设备有限公司 "
            "中标金额 1358000元 公告期限 自本公告发布之日起1个工作日")
    texts = [base, base + " 控制价 1000000 元", base + " 控制价 2000000 元"]
    records = [ExtractedRecord(f"https://e.test/{i}", "page", {"text": t}, {}) for i, t in enumerate(texts)]
    report = enrich_records(records, _Cfg())
    flags = [bool((r.evidence.get("_quality") or {}).get("near_duplicate")) for r in records]
    assert flags == [False, False, False]
    assert report["near_duplicates"] == 0

def test_dupe_filter_content_seen_uses_same_near_duplicate_policy():
    from omnicrawler.quality.dupe_filter import DualLayerDupeFilter

    base = "招标公告 项目名称 学校空调采购 中标供应商 某机电设备有限公司 中标金额 1358000元 公告期限 三个工作日"
    dupe = DualLayerDupeFilter(hamming_threshold=3)
    assert dupe.content_seen(base) is False
    assert dupe.content_seen(base + " 发布时间 2026-12-24 09:00:00") is True
    assert dupe.content_seen("转载：" + base) is True
    assert dupe.content_seen(base + " 控制价 1000000 元") is False
    assert dupe.content_seen(base + " 控制价 2000000 元") is False
