from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.quality.delivery_privacy import DeliveryPrivacy
from omnicrawler.services.delivery_trend import preview_delivery_trend
from omnicrawler.services.delivery_views import load_view
from omnicrawler.state import StateStore


def test_trend_comparison_exposes_observed_drop_without_guessing_cause(tmp_path: Path, capsys, monkeypatch) -> None:
    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "trend", "root": ".", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.test/"]},
    }), encoding="utf-8")
    database = tmp_path / "work" / "state.sqlite3"
    request = CrawlRequest("https://example.test/")
    with StateStore(database) as state:
        run = state.start_run("trend", str(config))
        inputs = [
            *({"date": "2030-01-12", "entity": k} for k in ["a", "b", "c", "d", "e", "a"]),
            *({"date": "2030-02-12", "entity": k} for k in ["a", "b", "c"]),
            {"date": None, "entity": "unknown date"},
            {"date": "2030-02-12", "entity": False},
            {"date": "2030-03-01", "entity": "outside exclusive end"},
        ]
        state.save_records(run, request, [ExtractedRecord(request.url, "supplier", row) for row in inputs])
        state.finish_run(run, "succeeded", {})
    named = tmp_path / "view.json"
    view_dir = tmp_path / "views"
    named.write_text(json.dumps({"version": 1, "name": "Suppliers", "fields": ["date", "entity"]}), encoding="utf-8")
    main(["delivery", "view-save", str(named), "--view-dir", str(view_dir)])
    capsys.readouterr()
    definition = tmp_path / "trend.json"
    body = {"version": 1, "date_path": ["date"], "entity_path": ["entity"],
            "previous": ["2030-01-01", "2030-02-01"], "current": ["2030-02-01", "2030-03-01"]}
    definition.write_text(json.dumps(body), encoding="utf-8")
    args = ["delivery", "trend-preview", "-c", str(config), "--run-id", run, "--view", "Suppliers",
            "--view-dir", str(view_dir), "--definition", str(definition)]
    database_before = database.read_bytes()
    main(args)
    report = json.loads(capsys.readouterr().out)
    assert report["observed_change_pct"] == -40
    assert report["windows"]["previous"]["observed_distinct_entities"] == 5
    assert report["windows"]["previous"]["contributing_rows"] == 6
    assert report["windows"]["current"]["unknown_entity_rows"] == report["unknown_date_rows"] == 1
    assert report["previous_entities_not_observed_in_current"] == {"count": 2, "sample": ["d", "e"]}
    assert report["cause"] == "not_determined" and not report["applied"] and report["network_requests"] == 0
    main(args)
    assert json.loads(capsys.readouterr().out) == report and database.read_bytes() == database_before
    definition.write_text(json.dumps({**body, "current": ["2030-01-15", "2030-03-01"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="不重叠"):
        preview_delivery_trend(database, run, load_view(view_dir, "Suppliers"), definition, privacy=DeliveryPrivacy())
    assert database.read_bytes() == database_before

    from omnicrawler.services import delivery_bundle

    definition.write_text(json.dumps(body), encoding="utf-8")
    monkeypatch.setattr(delivery_bundle, "_MAX_PREVIEW_SCAN_ROWS", 3)
    prefix = preview_delivery_trend(database, run, load_view(view_dir, "Suppliers"), definition,
                                    privacy=DeliveryPrivacy())
    assert prefix["scan_truncated"] is True
    assert prefix["observed_change_pct"] is None and prefix["previous_entities_not_observed_in_current"]["count"] is None
    assert database.read_bytes() == database_before
