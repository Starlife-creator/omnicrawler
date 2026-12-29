"""task_canvas_logic 纯逻辑单测（FINAL 长期债 #1 Phase C）。"""

from __future__ import annotations

from omnicrawler.gui.core.config_model import FieldDef
from omnicrawler.gui.views.task_canvas_logic import field_fingerprint, selector_kind


def test_trial_changed_during_execution_cannot_approve_current_task():
    from omnicrawler.gui.views.task_canvas_logic import trial_result_is_current

    assert trial_result_is_current(True, "original", "original")
    assert not trial_result_is_current(True, "original", "edited")
    assert not trial_result_is_current(False, "original", "original")

def _field(name: str = "title", selector: str = "h1", kind: str = "css") -> FieldDef:
    return FieldDef(name=name, selector=selector, selector_type=kind)


def test_trial_fingerprint_tracks_live_scope_without_changing_the_document() -> None:
    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.views.task_canvas_logic import crawl_fingerprint

    seed = "https://example.invalid/list"
    cfg = CrawlConfig(seed_urls=[seed], same_host=True, passthrough={"crawl": {"same_host": True}})
    original = crawl_fingerprint(cfg)
    cfg.project_name = "Renamed"
    cfg.output_formats = ["csv"]
    cfg.per_url_template_overrides["https://example.invalid/removed"] = "orphan"
    assert crawl_fingerprint(cfg) == original
    assert len(cfg.per_url_template_overrides) == 1  # No pruning during a read.
    cfg.same_host = False
    assert crawl_fingerprint(cfg) != original
    cfg.same_host = True
    assert crawl_fingerprint(cfg) == original
    cfg.per_url_template_overrides[seed] = "first"
    first = crawl_fingerprint(cfg)
    assert first != original
    cfg.per_url_template_overrides[seed] = "second"
    assert crawl_fingerprint(cfg) not in (original, first)
    del cfg.per_url_template_overrides[seed]
    assert crawl_fingerprint(cfg) == original


def test_fingerprint_stable_and_order_sensitive() -> None:
    a = field_fingerprint([_field("t"), _field("p")])
    a2 = field_fingerprint([_field("t"), _field("p")])
    b = field_fingerprint([_field("p"), _field("t")])
    assert a == a2, "同序同字段必须同指纹"
    assert a != b, "有序序列化：顺序变化必须改变指纹"


def test_fingerprint_ignores_non_core_attrs() -> None:
    """仅 name/selector/selector_type 参与序列化——展示性属性变更不失效。"""
    base = _field("t", "h1", "css")
    variant = _field("t", "h1", "css")
    if hasattr(variant, "required"):
        variant.required = not base.required
    assert field_fingerprint([base]) == field_fingerprint([variant])


def test_fingerprint_detects_selector_change() -> None:
    assert field_fingerprint([_field("t", "h1")]) != field_fingerprint([_field("t", "main h1")])


def test_selector_kind_classification() -> None:
    assert selector_kind("") == "css"
    assert selector_kind("h1.title") == "css"
    assert selector_kind("//div[@id='x']") == "xpath"
    assert selector_kind(".//span") == "xpath"
    assert selector_kind("(//a)[1]") == "xpath"
    assert selector_kind("a[@href]") == "xpath"  # [@ 谓词形式


def test_optional_question_uses_affected_rows_then_stable_field_name_not_preview():
    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.views.task_canvas_logic import optional_field_question

    cfg = CrawlConfig(fields=[_field("z"), _field("a"), _field("price")])
    row = {"name": "price", "requested": False, "required": False, "present": 6, "missing": 1,
           "valid": 6, "nulls": 0, "unassessed": 0}
    other = {**row, "present": 4, "missing": 3, "valid": 4}
    rows = [row, {**other, "name": "z"}, {**other, "name": "a"}]
    trial = {"status": "succeeded", "decision": "matched", "accepted": True, "records": 7, "run_id": "a" * 32,
             "preview": [{"price": "PRIVATE"}], "field_coverage": {"records": 7, "fields": rows}}
    assert optional_field_question(cfg, trial) == ("a", 7, 3)
    rows.reverse()
    assert optional_field_question(cfg, trial) == ("a", 7, 3)
    rows[0]["unassessed"] = 1
    assert optional_field_question(cfg, trial) == ("z", 7, 3)
    rows[-2].update(nulls=1, valid=3)
    assert optional_field_question(cfg, trial) == ("price", 7, 1)


def test_optional_question_requires_complete_unique_and_current_local_evidence():
    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.views.task_canvas_logic import optional_field_question

    cfg = CrawlConfig(fields=[_field("price")])
    row = {"name": "price", "requested": True, "required": False, "present": 6, "missing": 1,
           "valid": 6, "nulls": 0, "unassessed": 0}
    trial = {"status": "succeeded", "decision": "matched", "accepted": True, "records": 7, "run_id": "a" * 32,
             "field_coverage": {"records": 7, "fields": [row]}}
    assert optional_field_question(cfg, trial) == ("price", 7, 1)
    for change in ({"accepted": 1}, {"status": "failed"}, {"decision": "missing_required"}, {"run_id": ""},
                   {"records": 8}, {"field_coverage": None}, {"field_coverage": {"records": 7, "fields": [row, row]}}):
        assert optional_field_question(cfg, {**trial, **change}) is None
    for change in ({"missing": True}, {"missing": -1}, {"valid": 7}, {"required": True}, {"unassessed": 1},  # type: ignore[assignment]
                   {"nulls": 1}, {"present": 0, "missing": 7, "valid": 0}, {"name": "other"},
                   {"name": "<redacted>"}, {"present": 7, "valid": 7, "missing": 0}):
        coverage = {"records": 7, "fields": [{**row, **change}]}
        assert optional_field_question(cfg, {**trial, "field_coverage": coverage}) is None
    cfg.fields[0].required = True
    assert optional_field_question(cfg, trial) is None
    cfg.fields = [_field("price"), _field("price")]
    assert optional_field_question(cfg, trial) is None


def test_optional_question_divergence_prefers_balanced_split_over_largest_gap():
    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.views.task_canvas_logic import optional_field_question

    cfg = CrawlConfig(fields=[_field("guarantee"), _field("maximum_quantity")])
    rows = [
        {"name": "guarantee", "requested": True, "required": False, "present": 2, "missing": 16,
         "valid": 2, "nulls": 0, "unassessed": 0},
        {"name": "maximum_quantity", "requested": True, "required": False, "present": 6, "missing": 12,
         "valid": 6, "nulls": 0, "unassessed": 0},
    ]
    trial = {"status": "succeeded", "decision": "matched", "accepted": True, "records": 18,
             "run_id": "a" * 32, "field_coverage": {"records": 18, "fields": rows}}
    assert optional_field_question(cfg, trial) == ("guarantee", 18, 16)
    assert optional_field_question(cfg, trial, strategy="divergence") == ("maximum_quantity", 18, 12)


def test_optional_field_answer_changes_only_a_unique_optional_field() -> None:
    from omnicrawler.gui.core.config_model import CrawlConfig
    from omnicrawler.gui.views.task_canvas_logic import apply_optional_field_answer

    cfg = CrawlConfig(fields=[_field("price"), _field("title")])
    assert apply_optional_field_answer(cfg, "price", required=False) is False
    assert cfg.fields[0].required is False
    assert apply_optional_field_answer(cfg, "price", required=True) is True
    assert cfg.fields[0].required is True
    assert cfg.fields[1].required is False
    assert apply_optional_field_answer(cfg, "price", required=True) is False
    assert apply_optional_field_answer(cfg, "missing", required=True) is False
    cfg.fields = [_field("price"), _field("price")]
    assert apply_optional_field_answer(cfg, "price", required=True) is False
