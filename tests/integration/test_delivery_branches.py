from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.state import StateStore


def test_four_business_branches_share_one_local_evidence_scan(tmp_path: Path, capsys, monkeypatch) -> None:
    from omnicrawler.services import delivery_branches

    config = tmp_path / "task.yaml"
    config.write_text(json.dumps({
        "project": {"name": "branches", "root": ".", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.test/"]},
    }), encoding="utf-8")
    database = tmp_path / "work" / "state.sqlite3"
    request = CrawlRequest("https://example.test/")
    with StateStore(database) as state:
        run = state.start_run("branches", str(config))
        rows = [
            {"in_stock": True, "days": 2, "price": 25},
            {"in_stock": False, "days": 4, "price": 70},
            {},
            {"in_stock": 0, "days": "3", "price": False},
            {"in_stock": None, "days": 0, "price": 0},
        ]
        state.save_records(run, request, [ExtractedRecord(request.url, "product", row) for row in rows])
        state.finish_run(run, "succeeded", {})
    definition = tmp_path / "view.json"
    view_dir = tmp_path / "views"
    definition.write_text(json.dumps({"version": 1, "name": "Products", "fields": ["in_stock", "days", "price"]}),
                          encoding="utf-8")
    main(["delivery", "view-save", str(definition), "--view-dir", str(view_dir)])
    capsys.readouterr()
    manifest = tmp_path / "branches.json"
    def rule(path, op, value):
        return {"path": [path], "op": op, "value": value}
    branches = [
        {"name": "All", "conditions": []},
        {"name": "Local", "conditions": [rule("in_stock", "eq", True)]},
        {"name": "Three days", "conditions": [rule("days", "lte", 3)]},
        {"name": "Budget", "conditions": [rule("price", "lte", 50)]},
    ]
    manifest.write_text(json.dumps({"version": 1, "branches": branches}), encoding="utf-8")
    calls = []
    original = delivery_branches._projected_rows

    def observe(*args, **kwargs):
        calls.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(delivery_branches, "_projected_rows", observe)
    args = ["delivery", "branch-preview", "-c", str(config), "--run-id", run, "--view", "Products",
            "--view-dir", str(view_dir), "--conditions", str(manifest)]
    original_database = database.read_bytes()
    main(args)
    first = json.loads(capsys.readouterr().out)
    assert calls == [run] and database.read_bytes() == original_database
    assert first["status"] == "branch_preview" and first["projected_rows_scanned"] == 5
    assert not first["applied"] and not first["scan_truncated"] and first["network_requests"] == 0
    assert first["branches"] == {
        "All": {"matched": 5, "excluded": 0, "unknown": 0},
        "Local": {"matched": 1, "excluded": 1, "unknown": 3},
        "Three days": {"matched": 2, "excluded": 1, "unknown": 2},
        "Budget": {"matched": 2, "excluded": 1, "unknown": 2},
    }
    main(args)
    assert json.loads(capsys.readouterr().out) == first
    assert calls == [run, run]
    branches[1]["conditions"] = [rule("unauthorized_field", "eq", True)]
    manifest.write_text(json.dumps({"version": 1, "branches": branches}), encoding="utf-8")
    from omnicrawler.quality.delivery_privacy import DeliveryPrivacy
    from omnicrawler.services.delivery_views import load_view

    with pytest.raises(ValueError, match="已选"):
        delivery_branches.preview_delivery_branches(database, run, load_view(view_dir, "Products"),
                                                     manifest, privacy=DeliveryPrivacy())
    assert calls == [run, run] and database.read_bytes() == original_database


def test_redacted_values_do_not_reveal_membership() -> None:
    from omnicrawler.services.delivery_branches import _Condition, _matches

    assert _matches({"price": "[REDACTED:phone]"}, (_Condition(("price",), "is_null"),)) is None
    assert _matches({"price": "[REDACTED:phone]"}, (_Condition(("price",), "eq", "guess"),)) is None
    assert _matches({"price": 0}, (_Condition(("price",), "lte", 0),)) is True
