from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.config import load_config
from omnicrawler.quality.delivery_privacy import delivery_privacy
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.delivery_views import DeliveryView, save_view
from omnicrawler.services.getting_started import create_starter


def _run(root: Path, rows: list[dict], *, privacy=None):
    path = create_starter(root)
    raw = json.loads(json.dumps({"items": rows}))
    (path.parent / "items.json").write_text(json.dumps(raw), encoding="utf-8")
    import yaml

    task = yaml.safe_load(path.read_text(encoding="utf-8"))
    fields = rows[0] if privacy is not None else ("sku", "value", "unit")
    task["extract"]["fields"] = {k: {"path": k, "preserve_null": True} for k in fields}
    if privacy is not None:
        task["outputs"]["privacy"] = privacy
    path.write_text(yaml.safe_dump(task), encoding="utf-8")
    result = ApplicationService(path).run()
    assert result["status"] == "succeeded"
    return load_config(path), result["run_id"]


def test_closed_route_comparison_separates_units_types_and_missing_entities(tmp_path, capsys):
    from omnicrawler.services.delivery_route_compare import preview_routes

    left, old = _run(tmp_path / "original", [
        {"sku": "a", "value": 1, "unit": "JPY"}, {"sku": "b", "value": 1, "unit": "JPY"},
        {"sku": "c", "value": 1, "unit": "JPY"}, {"sku": "missing", "value": 1, "unit": "JPY"},
    ])
    right, new = _run(tmp_path / "candidate", [
        {"sku": "a", "value": 1, "unit": "JPY"}, {"sku": "b", "value": True, "unit": "JPY"},
        {"sku": "c", "value": 1, "unit": "USD"}, {"sku": "extra", "value": 1, "unit": "JPY"},
    ])
    view = DeliveryView("paired approved fields", ("sku", "value", "unit"))
    definition = tmp_path / "pair.json"
    definition.write_text(json.dumps({"version": 1, "entity_path": ["sku"], "fields": [["value"]],
                                      "guards": [["unit"]]}), encoding="utf-8")
    view_dir = tmp_path / "views"
    save_view(view_dir, view.to_dict())
    main(["delivery", "route-preview", "-c", str(left.path), "--run-id", old,
          "--against-config", str(right.path), "--against-run-id", new, "--view-dir", str(view_dir),
          "--view", view.name, "--definition", str(definition)])
    report = json.loads(capsys.readouterr().out)
    assert report["matched_entities"] == 3
    assert report["left_only"] == report["right_only"] == 1
    assert report["fields"] == [{"path": ["value"], "equal": 1, "different": 1, "unknown": 0, "different_guard": 1}]
    assert report["sample_equivalent"] is False
    assert report["network_requests"] == 0 and report["applied"] is False
    assert "JPY" not in json.dumps(report) and "USD" not in json.dumps(report)
    with pytest.raises(ValueError, match="无法共同核对"):
        preview_routes((replace(left, path=right.path), old, delivery_privacy(left, sharing=True)),
                       (right, new, delivery_privacy(right, sharing=True)), view, definition)


def test_equal_sample_remains_a_non_authorizing_preview(tmp_path):
    from omnicrawler.services.delivery_route_compare import preview_routes

    records = [{"sku": "same", "value": 0, "unit": "JPY"}]
    left, old = _run(tmp_path / "left", records)
    right, new = _run(tmp_path / "right", records)
    view = DeliveryView("paired fields", ("sku", "value", "unit"))
    definition = tmp_path / "pair.json"
    definition.write_text(json.dumps({"version": 1, "entity_path": ["sku"], "fields": [["value"]],
                                      "guards": [["unit"]]}), encoding="utf-8")
    report = preview_routes((left, old, delivery_privacy(left, sharing=True)),
                            (right, new, delivery_privacy(right, sharing=True)), view, definition)
    assert report["sample_equivalent"] is True
    assert report["matched_entities"] == report["fields"][0]["equal"] == 1
    assert report["execution_authorized"] is report["applied"] is False


@pytest.fixture
def _isolated_profile(tmp_path, monkeypatch):
    monkeypatch.setattr("omnicrawler.quality.delivery_privacy.profile_path", lambda: tmp_path / "profile.json")


def _definition(root, fields):
    path = root / "pair.json"
    path.write_text(json.dumps({
        "version": 1, "entity_path": ["sku"], "fields": fields, "guards": [["unit"]],
    }), encoding="utf-8")
    return path


def _cli_pair(tmp_path, capsys, left, right, view, fields):
    view_dir = tmp_path / "views"
    save_view(view_dir, view.to_dict())
    definition = _definition(tmp_path, fields)
    main(["delivery", "route-preview", "-c", str(left[0].path), "--run-id", left[1],
          "--against-config", str(right[0].path), "--against-run-id", right[1], "--view-dir", str(view_dir),
          "--view", view.name, "--definition", str(definition)])
    report = json.loads(capsys.readouterr().out)
    assert report["network_requests"] == 0 and report["applied"] is report["execution_authorized"] is False
    return report


@pytest.mark.usefixtures("_isolated_profile")
@pytest.mark.parametrize("column", ["sku", "unit", "value"])
@pytest.mark.parametrize("both", [True, False])
def test_mask_collisions_are_not_evidence_even_when_only_one_side_masks(tmp_path, capsys, column, both):
    row = {"sku": "A1", "unit": "JPY", "value": 0, "visible": False}
    rule = {"rules": [{"path": [column], "action": "mask"}]}
    left = _run(tmp_path / "left", [{**row, column: "AB64CD"}], privacy=rule)
    right = _run(tmp_path / "right", [{**row, column: "AB28CD" if both else "AB**CD"}],
                 privacy=rule if both else {})
    view = DeliveryView("approved", tuple(row))
    report = _cli_pair(tmp_path, capsys, left, right, view, [["value"], ["visible"]])
    assert report["left"]["projected_sha256"] == report["right"]["projected_sha256"]
    assert report["sample_equivalent"] is False
    assert not any(value in json.dumps(report) for value in ("AB64CD", "AB28CD", "AB**CD"))
    if column == "sku":
        assert report["matched_entities"] == 0
        assert report["left"]["unusable_keys"] == 1 and report["right"]["unusable_keys"] == int(both)
    else:
        assert report["matched_entities"] == 1
        first, visible = report["fields"]
        assert first["unknown"] == 1 and first["equal"] == first["different"] == first["different_guard"] == 0
        assert visible["equal"] == int(column == "value")
        assert visible["unknown"] == int(column == "unit")


@pytest.mark.usefixtures("_isolated_profile")
def test_literal_stars_and_unselected_masked_fields_are_not_erased(tmp_path, capsys):
    row = {"sku": "AB**CD", "unit": "alias:literal", "value": "****", "other": "unused"}
    rule = {"rules": [{"path": ["other"], "action": "mask"}]}
    left = _run(tmp_path / "left", [row], privacy=rule)
    right = _run(tmp_path / "right", [{**row, "other": "different"}], privacy=rule)
    for fields in (("sku", "unit", "value"), tuple(row)):
        report = _cli_pair(tmp_path, capsys, left, right, DeliveryView(f"approved {len(fields)}", fields), [["value"]])
        assert report["sample_equivalent"] is True
        assert report["fields"][0]["equal"] == 1


@pytest.mark.usefixtures("_isolated_profile")
@pytest.mark.parametrize("action", ["mask", "remove"])
def test_inline_transformation_is_unknown_on_that_row_only(tmp_path, capsys, action):
    first = {"sku": "A", "unit": "JPY", "value": "outside aaaa@example.invalid text"}
    second = {"sku": "B", "unit": "JPY", "value": "same"}
    left = _run(tmp_path / "left", [first, second], privacy={"action": action})
    right = _run(tmp_path / "right", [{**first, "value": "outside aabb@example.invalid text"}, second],
                 privacy={"action": action})
    report = _cli_pair(tmp_path, capsys, left, right, DeliveryView("approved", tuple(first)), [["value"]])
    assert report["left"]["projected_sha256"] == report["right"]["projected_sha256"]
    assert report["matched_entities"] == 2 and report["sample_equivalent"] is False
    assert report["fields"] == [{"path": ["value"], "equal": 1, "different": 0, "unknown": 1, "different_guard": 0}]


@pytest.mark.usefixtures("_isolated_profile")
def test_child_paths_track_inheritance_but_not_the_same_name_under_another_parent(tmp_path, capsys):
    row = {"sku": "local", "unit": "JPY", "item": {"count": "AB**CD", "ok": 0}, "branch": {"count": "AB**CD"}}
    rule = {"rules": [{"path": ["item"], "action": "mask"}, {"path": ["item", "ok"], "action": "keep"}]}
    left = _run(tmp_path / "left", [row], privacy=rule)
    right = _run(tmp_path / "right", [row], privacy=rule)
    paths = (("item", "count"), ("item", "ok"), ("branch", "count"))
    view = DeliveryView("approved", ("sku", "unit"), field_paths=paths)
    report = _cli_pair(tmp_path, capsys, left, right, view, [list(path) for path in paths])
    assert [v["unknown"] for v in report["fields"]] == [1, 0, 0]
    assert [v["equal"] for v in report["fields"]] == [0, 1, 1]
    assert report["sample_equivalent"] is False


@pytest.mark.usefixtures("_isolated_profile")
@pytest.mark.parametrize("action", ["alias", "label", "remove"])
def test_actual_replacements_never_prove_equality(tmp_path, action):
    from omnicrawler.quality.delivery_privacy import DeliveryPrivacy
    from omnicrawler.services.delivery_route_compare import preview_routes

    row = {"sku": "A", "unit": "JPY", "value": "same", "blank": None, "ok": 0, "enabled": False}
    left, old = _run(tmp_path / "left", [row], privacy={})
    right, new = _run(tmp_path / "right", [row], privacy={})
    rule = DeliveryPrivacy(enabled=True, rules={("value",): action}, scope="fixture", alias_key=b"fixture")
    view = DeliveryView("approved", tuple(row))
    definition = _definition(tmp_path, [["value"], ["blank"], ["ok"], ["enabled"]])
    report = preview_routes((left, old, rule), (right, new, rule), view, definition)
    assert report["matched_entities"] == 1 and report["sample_equivalent"] is False
    assert [(m["unknown"], m["equal"]) for m in report["fields"]] == [(1, 0), (1, 0), (0, 1), (0, 1)]
    assert report["execution_authorized"] is report["applied"] is False


def test_only_retained_alias_paths_lose_evidence_without_changing_the_projection():
    from collections import Counter

    from omnicrawler.quality.delivery_privacy import DeliveryPrivacy
    from omnicrawler.services.delivery_bundle import _projected_row

    policy = DeliveryPrivacy(enabled=True, rules={
        ("canonical",): "mask", ("canonical", "quantity"): "keep", ("uri",): "keep",
    })
    row = {"alternate": {"value": "AB**CD", "quantity": 2}, "unchanged": {"value": "other"},
           "uri": "https://example.invalid/data?api_key=fixture-only"}
    evidence = {"_field_alias_conflicts_2": [{"field": "canonical", "values": {
        "canonical": {"value": "not selected"}, "alternate": row["alternate"],
        "unchanged": {"value": "previous"}, "absent": {"value": "not selected"},
    }}]}
    columns = (("alternate", "value"), ("alternate", "quantity"), ("unchanged", "value"), ("uri",))
    counts, tracked = Counter(), Counter()
    comparable = {("not selected",)}
    expected = _projected_row(row, evidence, columns, policy, counts)
    checked = _projected_row(row, evidence, columns, policy, tracked, comparable=comparable)
    assert checked == expected and tracked == counts
    assert b"not selected" not in checked[1] and b"fixture-only" not in checked[1]
    assert comparable == {("alternate", "quantity"), ("unchanged", "value")}
    _projected_row(row, None, columns, DeliveryPrivacy(), None, comparable=comparable)
    assert comparable == set(columns)
