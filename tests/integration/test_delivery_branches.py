from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
import yaml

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
    assert first["parent_config_check"] == "legacy_unverified"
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


@pytest.mark.parametrize("change", ["none", "path", "task", "rules", "edit", "other_edit",
                                    "missing_setup", "invalid_setup", "duplicate_setup", "no_identity",
                                    "no_delivery", "lost_row", "restored_edit"])
def test_branch_preview_checks_parent_before_reading_fields(tmp_path, capsys, monkeypatch, change):
    from omnicrawler.core.config import load_config
    from omnicrawler.services import delivery_branches
    from omnicrawler.services.application_service import ApplicationService
    from omnicrawler.services.delivery_views import DeliveryView, save_view
    from omnicrawler.services.getting_started import create_starter

    task = create_starter(tmp_path)
    result = ApplicationService(task).run()
    assert result["status"] == "succeeded"
    run = result["run_id"]
    config = load_config(task)
    database = config.workspace / "state.sqlite3"
    product = Path(result["export"]["files"]["jsonl"])
    sealed = product.read_bytes()
    manifest = tmp_path / "branches.json"
    rule = {"path": ["in_stock"], "op": "eq", "value": True}
    manifest.write_text(json.dumps({"version": 1, "branches": [{"name": "Local", "conditions": [rule]}]}))
    directory = tmp_path / "views"
    save_view(directory, DeliveryView("Products", ("in_stock",)).to_dict())

    if change == "path":
        copy = task.with_name("another.yaml")
        copy.write_bytes(task.read_bytes())
        task = copy
    elif change in {"task", "rules"}:
        raw = yaml.safe_load(task.read_bytes())
        if change == "task":
            raw["project"]["task_id"] = "a" * 32
        else:
            raw["extract"]["fields"].pop("in_stock")
        task.write_text(yaml.safe_dump(raw), encoding="utf8")
    elif change in {"edit", "other_edit", "restored_edit"}:
        with StateStore(database) as state:
            key = json.loads(sealed.splitlines()[0])["record_id"]
            if change == "other_edit":
                other = state.start_run("another", str(task))
                request = CrawlRequest((task.parent / "items.json").as_uri())
                state.save_records(other, request, [ExtractedRecord(request.url, "item", {"in_stock": False})])
                key = state.rows("SELECT record_id FROM records WHERE run_id=?", (other,))[0]["record_id"]
                state.begin_export(other, "default", f"{other}:export:default")
                state.finish_run(other, "succeeded", {})
            original = json.loads(sealed.splitlines()[0])["data"]["in_stock"]
            state.edit_record(key, "in_stock", not original)
            if change == "restored_edit":
                state.edit_record(key, "in_stock", original)
    elif change != "none":
        from contextlib import closing

        with closing(sqlite3.connect(database)) as db, db:
            if change == "missing_setup":
                db.execute("DELETE FROM stage_checkpoints WHERE run_id=? AND stage='setup'", (run,))
            elif change == "invalid_setup":
                db.execute("UPDATE stage_checkpoints SET payload_json='{}' WHERE run_id=? AND stage='setup'", (run,))
            elif change == "duplicate_setup":
                original, = db.execute("SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='setup'",
                                       (run,)).fetchone()
                duplicate = '{"config_sha256":"",' + original.lstrip()[1:]
                assert json.loads(duplicate) == json.loads(original)
                db.execute("UPDATE stage_checkpoints SET payload_json=? WHERE run_id=? AND stage='setup'",
                           (duplicate, run))
            elif change == "no_identity":
                db.execute("DELETE FROM run_identities WHERE run_id=?", (run,))
            elif change == "lost_row":
                db.execute("DELETE FROM records WHERE record_id=?", (json.loads(sealed.splitlines()[0])["record_id"],))
            else:
                db.execute("UPDATE export_commits SET status='failed' WHERE run_id=?", (run,))

    args = ["delivery", "branch-preview", "-c", str(task), "--run-id", run, "--view", "Products",
            "--view-dir", str(directory), "--conditions", str(manifest)]
    capsys.readouterr()
    before = database.read_bytes()
    if change in {"none", "other_edit"}:
        main(args)
        report = json.loads(capsys.readouterr().out)
        assert report["parent_config_check"] == "matched_setup"
        assert report["branches"]["Local"] == {"matched": 2, "unknown": 0, "excluded": 1}
    else:
        monkeypatch.setattr(delivery_branches, "_projected_rows", lambda *_a, **_k: pytest.fail("read rows"))
        with pytest.raises(SystemExit):
            main(args)
        assert "branch_preview" not in capsys.readouterr().out
    assert product.read_bytes() == sealed and database.read_bytes() == before

@pytest.mark.parametrize("marker", ["odd_export_key", "export_input", "mixed_history"])
def test_legacy_branch_rejects_ambiguous_export_history(tmp_path, capsys, monkeypatch, marker):
    from omnicrawler.services import delivery_branches
    from omnicrawler.services.delivery_views import DeliveryView, save_view

    task = tmp_path / "task.yaml"
    task.write_text(json.dumps({
        "project": {"name": "legacy", "root": ".", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://example.test/"]},
    }), encoding="utf8")
    database = tmp_path / "work" / "state.sqlite3"
    with StateStore(database) as state:
        run = state.start_run("legacy", str(task))
        if marker == "export_input":
            state.save_checkpoint(run, "export_input", "odd", {})
        elif marker == "mixed_history":
            other = state.start_run("another", str(task))
            state.begin_export(other, "default", f"{other}:export:default")
            state.finish_run(other, "succeeded", {})
        else:
            state.begin_export(run, "default", "odd-default")
        state.finish_run(run, "succeeded", {})
    manifest = tmp_path / "branches.json"
    manifest.write_text(json.dumps({"version": 1, "branches": [{"name": "All", "conditions": []}]}))
    directory = tmp_path / "views"
    save_view(directory, DeliveryView("Products", ("in_stock",)).to_dict())
    args = ["delivery", "branch-preview", "-c", str(task), "--run-id", run, "--view", "Products",
            "--view-dir", str(directory), "--conditions", str(manifest)]
    before = database.read_bytes()
    monkeypatch.setattr(delivery_branches, "_projected_rows", lambda *_a, **_k: pytest.fail("read rows"))
    with pytest.raises(SystemExit):
        main(args)
    output = capsys.readouterr()
    assert "branch_preview" not in output.out
    assert "交付" in output.err
    assert database.read_bytes() == before
