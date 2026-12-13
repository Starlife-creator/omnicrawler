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


def _run(root: Path, rows: list[dict]):
    path = create_starter(root)
    raw = json.loads(json.dumps({"items": rows}))
    (path.parent / "items.json").write_text(json.dumps(raw), encoding="utf-8")
    import yaml

    task = yaml.safe_load(path.read_text(encoding="utf-8"))
    task["extract"]["fields"] = {k: {"path": k, "preserve_null": True} for k in ("sku", "value", "unit")}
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
