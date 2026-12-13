"""N1：基因增强单元测试 — 缺失字段补提 + 反馈进化 + 性能上限。

覆盖：默认关闭、字段级去重、单/多节点取值、命中/未命中反馈、冷启动无基因、
MAX_AUGMENT_FIELDS_PER_PAGE 硬上限，以及转交 doc_extractors 的
regex / jsonpath / text 三种基因类型与未知类型的跳过口径。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.quality.gene_augment import MAX_AUGMENT_FIELDS_PER_PAGE, gene_augment_html
from omnicrawler.state.scene_store import SceneStore

_FIXTURE_URL = "https://example.invalid/fixture"


def _html(body: str) -> FetchResult:
    """用真实响应模型测试解码和补提，不发送 HTTP 请求。"""
    return FetchResult(
        request=CrawlRequest(_FIXTURE_URL),
        final_url=_FIXTURE_URL,
        status=200,
        headers={"content-type": "text/html; charset=utf-8"},
        body=body.encode("utf-8"),
        elapsed_seconds=0.0,
    )


def _rec(data: dict[str, Any]) -> ExtractedRecord:
    return ExtractedRecord(_FIXTURE_URL, "item", data)


def _seed_gene(db, scene: str, slot: str, selector: str, selector_type: str = "css") -> None:
    with SceneStore(db) as store:
        store.upsert_gene(scene, slot, selector, selector_type=selector_type)


def _fields(*names: str) -> dict:
    return {name: {"selector": "h1"} for name in names}


# ── 默认关闭（零行为）──────────────────────────────────

def test_inactive_without_scene(tmp_path) -> None:
    db = tmp_path / "scene.sqlite3"
    with SceneStore(db):
        pass
    stats = gene_augment_html(_html("<p>x</p>"), [_rec({"t": ""})], _fields("t"), "", db)
    assert stats == {
        "active": False,
        "augmented": 0,
        "hit": 0,
        "miss": 0,
        "skipped_no_gene": 0,
        "skipped_unsupported_type": 0,
        "skipped_no_document": 0,
    }


def test_inactive_db_missing(tmp_path) -> None:
    stats = gene_augment_html(_html("<p>x</p>"), [_rec({"t": ""})], _fields("t"), "scene", tmp_path / "nope.sqlite3")
    assert stats["active"] is False


def test_no_missing_fields(tmp_path) -> None:
    db = tmp_path / "scene.sqlite3"
    with SceneStore(db):
        pass
    stats = gene_augment_html(_html("<h1>y</h1>"), [_rec({"t": "已有值"})], _fields("t"), "scene", db)
    assert stats["active"] is True
    assert stats["augmented"] == 0  # 无缺失字段不激活补提


# ── 命中 / 未命中 / 冷启动 ─────────────────────────────

def test_css_single_node_hit(tmp_path) -> None:
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "title", ".title")
    result = _html('<html><body><h1 class="title">Foo</h1></body></html>')
    record = _rec({"title": ""})
    stats = gene_augment_html(result, [record], _fields("title"), "scene", db)
    assert stats["hit"] == 1
    assert stats["augmented"] == 1
    assert record.data["title"] == "Foo"  # 补提值写回


def test_css_multi_node_list(tmp_path) -> None:
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "tags", ".item")
    result = _html('<html><body><span class="item">a</span><span class="item">b</span></body></html>')
    record = _rec({"tags": []})
    stats = gene_augment_html(result, [record], _fields("tags"), "scene", db)
    assert stats["hit"] == 1
    assert record.data["tags"] == ["a", "b"]  # 多节点 → list


def test_gene_miss_records_feedback(tmp_path) -> None:
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "title", ".nope")  # 选择器不命中
    result = _html('<html><body><h1>X</h1></body></html>')
    record = _rec({"title": ""})
    stats = gene_augment_html(result, [record], _fields("title"), "scene", db)
    assert stats["miss"] == 1
    assert stats["augmented"] == 0
    assert record.data["title"] == ""  # 未命中不写回
    # 反馈落库：misses 已 +1
    with SceneStore(db) as store:
        row = store.top_genes("scene", "title", limit=1)[0]
        assert row["misses"] == 1
        assert row["hits"] == 0


def test_no_gene_skipped(tmp_path) -> None:
    db = tmp_path / "scene.sqlite3"
    with SceneStore(db):
        pass
    stats = gene_augment_html(_html("<h1>x</h1>"), [_rec({"t": ""})], _fields("t"), "scene", db)
    assert stats["skipped_no_gene"] == 1
    assert stats["augmented"] == 0


# ── regex / jsonpath / text：转交 doc_extractors ────────

_REPORT_HTML = (
    "<html><body><p>公司名称：星云科技</p><p>营业收入 12.5 亿元</p>"
    "<p>归属于上市公司股东的净利润 3.1 亿元</p><p>2026年9月18日</p></body></html>"
)


def test_regex_gene_hits_on_page_text(tmp_path) -> None:
    """regex 基因在页面全文上匹配并补提成功（此前会被 cssselect 吞成 miss）。"""
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "company", r"公司(?:名称|全称)[：:]\s*([^\s，。,；]+)", selector_type="regex")
    record = _rec({"company": ""})
    stats = gene_augment_html(_html(_REPORT_HTML), [record], _fields("company"), "scene", db)
    assert stats["hit"] == 1
    assert stats["miss"] == 0
    assert record.data["company"] == "星云科技"  # 捕获组 1
    with SceneStore(db) as store:
        row = store.top_genes("scene", "company", limit=1)[0]
        assert row["hits"] == 1
        assert row["misses"] == 0


def test_regex_gene_miss_records_feedback(tmp_path) -> None:
    """regex 真的不匹配时，仍然要如实记 miss。"""
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "company", r"不存在的字段[：:]\s*(\S+)", selector_type="regex")
    stats = gene_augment_html(_html(_REPORT_HTML), [_rec({"company": ""})], _fields("company"), "scene", db)
    assert stats["miss"] == 1
    assert stats["hit"] == 0


def test_bundled_scene_regex_genes_all_hit(tmp_path) -> None:
    """出厂年报场景的 4 个 regex 基因全部命中，且适应度不再被假 miss 污染。"""
    db = tmp_path / "scene.sqlite3"
    with SceneStore(db):
        pass
    yaml_path = (
        Path(__file__).resolve().parents[3] / "src" / "omnicrawler" / "scenes" / "annual_report.yaml"
    )
    slots = re.findall(
        r"- slot: (\w+)\n\s+selector: '([^']+)'\n\s+selector_type: regex",
        yaml_path.read_text(encoding="utf-8"),
    )
    assert len(slots) == 4, "年报场景应含 4 个 regex 基因"
    for slot, selector in slots:
        _seed_gene(db, "annual_report", slot, selector, selector_type="regex")
    record = _rec({slot: "" for slot, _ in slots})
    fields = {slot: {"selector": "h1"} for slot, _ in slots}
    stats = gene_augment_html(_html(_REPORT_HTML), [record], fields, "annual_report", db)
    assert stats["hit"] == len(slots)
    assert stats["miss"] == 0
    assert record.data["company"] == "星云科技"
    assert record.data["revenue"] == "12.5"
    with SceneStore(db) as store:
        for slot, _ in slots:
            row = store.top_genes("annual_report", slot, limit=1)[0]
            assert row["hits"] == 1
            assert row["misses"] == 0


def test_jsonpath_gene_hits_jsonld(tmp_path) -> None:
    """jsonpath 基因作用于页内 JSON-LD。"""
    db = tmp_path / "scene.sqlite3"
    html = (
        '<html><body><script type="application/ld+json">'
        '{"@type":"Article","headline":"标题在这里"}</script></body></html>'
    )
    _seed_gene(db, "scene", "headline", "$.headline", selector_type="jsonpath")
    record = _rec({"headline": ""})
    stats = gene_augment_html(_html(html), [record], _fields("headline"), "scene", db)
    assert stats["hit"] == 1
    assert record.data["headline"] == "标题在这里"


def test_text_gene_hits(tmp_path) -> None:
    """text 基因走 TextDocExtractor 的子串匹配。"""
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "marker", "星云科技", selector_type="text")
    record = _rec({"marker": ""})
    stats = gene_augment_html(_html(_REPORT_HTML), [record], _fields("marker"), "scene", db)
    assert stats["hit"] == 1
    assert record.data["marker"] == "星云科技"


def test_unknown_selector_type_skipped_without_miss(tmp_path) -> None:
    """未知类型：跳过且不写反馈，不把好基因压低。"""
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "title", "whatever", selector_type="javascript")
    record = _rec({"title": ""})
    stats = gene_augment_html(_html("<h1>x</h1>"), [record], _fields("title"), "scene", db)
    assert stats["skipped_unsupported_type"] == 1
    assert stats["miss"] == 0
    assert stats["hit"] == 0
    assert record.data["title"] == ""
    with SceneStore(db) as store:
        row = store.top_genes("scene", "title", limit=1)[0]
        assert row["misses"] == 0
        assert row["hits"] == 0


def test_css_multi_node_still_list(tmp_path) -> None:
    """css 多节点仍返回 list（不得因转交 doc_extractors 而退化为首节点）。"""
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "tags", ".item")
    record = _rec({"tags": []})
    html = '<html><body><span class="item">a</span><span class="item">b</span></body></html>'
    stats = gene_augment_html(_html(html), [record], _fields("tags"), "scene", db)
    assert stats["hit"] == 1
    assert record.data["tags"] == ["a", "b"]


# ── 性能：字段级去重 + 硬上限 ──────────────────────────

def test_field_level_dedupe(tmp_path) -> None:
    """100 条记录 × 2 缺失字段 → 每字段只补一次（非 200 次）。"""
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "title", ".title")
    _seed_gene(db, "scene", "date", ".date")
    result = _html(
        '<html><body><h1 class="title">T</h1>'
        '<span class="date">2026</span></body></html>'
    )
    records = [_rec({"title": "", "date": ""}) for _ in range(100)]
    stats = gene_augment_html(result, records, _fields("title", "date"), "scene", db)
    assert stats["augmented"] == 2  # 字段去重：2 个字段各补一次
    assert stats["hit"] == 2
    assert records[0].data["title"] == "T"
    assert records[0].data["date"] == "2026"
    # 后续记录不填（样本反馈而非全量补全）
    assert records[1].data["title"] == ""


def test_max_fields_cap(tmp_path) -> None:
    """超过 MAX_AUGMENT_FIELDS_PER_PAGE 的缺失字段被截断。"""
    db = tmp_path / "scene.sqlite3"
    result = _html('<html><body><h1 class="t">v</h1></body></html>')
    fields: dict = {}
    for i in range(MAX_AUGMENT_FIELDS_PER_PAGE + 5):
        name = f"f{i:02d}"
        fields[name] = {"selector": "h1"}
        _seed_gene(db, "scene", name, ".t")
    records = [_rec({name: "" for name in fields})]
    stats = gene_augment_html(result, records, fields, "scene", db)
    assert stats["hit"] <= MAX_AUGMENT_FIELDS_PER_PAGE
    assert stats["augmented"] == MAX_AUGMENT_FIELDS_PER_PAGE  # cap 截断


# ── 异常韧性 ────────────────────────────────────────────

def test_malformed_html_failsafe(tmp_path) -> None:
    """畸形 HTML 不崩，返回零统计。"""
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "scene", "title", ".title")
    stats = gene_augment_html(_html("<html><body>"), [_rec({"title": ""})], _fields("title"), "scene", db)
    assert stats["augmented"] == 0


def test_corrupt_db_failsafe(tmp_path) -> None:
    """损坏的 scene.sqlite3 不崩，静默降级。"""
    db = tmp_path / "scene.sqlite3"
    db.write_bytes(b"not a sqlite db")
    stats = gene_augment_html(_html("<h1>x</h1>"), [_rec({"t": ""})], _fields("t"), "scene", db)
    assert stats["augmented"] == 0


def test_scene_gap_preserves_intentional_null_empty_false_zero_and_review(tmp_path):
    db = tmp_path / "scene.sqlite3"
    data = {"price": 0, "stock": False, "nothing": None, "blank": "", "empty": []}
    record = _rec(dict(data))
    reviewed = _rec({"confirmed": ""})
    reviewed.evidence["_review"] = {"edits": [{"field": "confirmed"}]}
    for name in [*data, "confirmed"]:
        _seed_gene(db, "catalog", name, ".alt")
    fields = {key: {"strict_json": True, "nullable": True, "allow_empty": True} for key in data}
    result = _html('<span class="alt">29</span>')
    first = gene_augment_html(result, [record], fields, "catalog", db)
    second = gene_augment_html(result, [reviewed], _fields("confirmed"), "catalog", db)
    assert first["hit"] == second["hit"] == 0
    assert record.data == data and reviewed.data == {"confirmed": ""}
    with SceneStore(db) as store:
        assert all(row["hits"] == row["misses"] == 0 for row in store.top_genes("catalog", limit=10, min_trials=0))


def test_scene_gap_row_scope_requires_native_unique_anchors_and_original_trace(tmp_path):
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "catalog", "price", ".alt")
    fields = {"price": {"selector": ".primary"}}
    result = _html('<article><span class="alt">19</span></article><article><span class="alt">29</span></article>')

    def row(index):
        return ExtractedRecord(_FIXTURE_URL, "html_item", {"sku": "x"}, {
            "item": index, "price": {"source_url": _FIXTURE_URL, "matches": 0, "clean_value": None},
        })

    for case in ("duplicate", "boolean", "missing_trace", "wrong_source", "nested", "conflict",
                 "unproven", "empty_match", "foreign_attempt", "contradiction"):
        records = [row(1), row(2)]
        page = result
        if case == "duplicate":
            records[1].evidence["item"] = 1
        elif case == "boolean":
            records[0].evidence["item"] = True
        elif case == "missing_trace":
            records[0].evidence.pop("price")
            records[1].evidence.pop("price")
        elif case == "wrong_source":
            records[0].source_url = "https://example.invalid/other"
        elif case == "unproven":
            for record in records:
                record.evidence["price"] = {"source_url": _FIXTURE_URL}
        elif case == "empty_match":
            for record in records:
                record.evidence["price"] = {"source_url": _FIXTURE_URL, "candidate": None, "attempts": [{"matches": 1}]}
        elif case in {"foreign_attempt", "contradiction"}:
            for record in records:
                record.evidence["price"]["attempts"] = [{"matches": 0}]
                if case == "foreign_attempt":
                    record.evidence["price"]["attempts"][0]["source_url"] = "https://example.invalid/other"
                else:
                    record.evidence["price"]["matches"] = 1
        elif case == "conflict":
            for record in records:
                record.evidence["price"]["conflicts"] = ["not resolved"]
        else:
            page = _html('<article><article><span class="alt">19</span></article></article>')
        stats = gene_augment_html(page, records, fields, "catalog", db, item_selector="article")
        assert stats["hit"] == stats["miss"] == 0 and all("price" not in rec.data for rec in records), case


def test_scene_gap_keeps_explicit_multi_value_scope_and_same_page_cap(tmp_path):
    db = tmp_path / "scene.sqlite3"
    _seed_gene(db, "catalog", "tag", ".alt")
    records = [ExtractedRecord(_FIXTURE_URL, "html_item", {"sku": index}, {
        "item": index, "tag": {"source_url": _FIXTURE_URL, "matches": 0, "clean_value": None},
    }) for index in (1, 2)]
    page = _html('<article><b class="alt">x</b><b class="alt">y</b></article>'
                 '<article><b class="alt">different</b></article>')
    counts = gene_augment_html(page, records, {"tag": {"all": True}}, "catalog", db, item_selector="article")
    assert counts["hit"] == 1 and counts["augmented"] == 1
    assert records[0].data["tag"] == ["x", "y"] and records[0].evidence["tag"]["matches"] == 2
    assert "tag" not in records[1].data
