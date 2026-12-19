"""K20 no-op delivery: equal verified business output does not republish old files."""
from __future__ import annotations

import hashlib
import json

import pytest

from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.verified_delivery import VerifiedDeliveryUnavailableError, read_verified_delivery
from omnicrawler.state import StateStore


def _task(root, monkeypatch):
    home = root / "profile"
    home.mkdir()
    for name in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                 "XDG_CACHE_HOME", "OMNICRAWL_INSTALL_ROOT", "OMNICRAWL_PORTABLE_ROOT"):
        monkeypatch.setenv(name, str(home))
    path = root / "task.json"
    path.write_text(json.dumps({
        "project": {"name": "owned-k20-noop", "root": ".", "workspace": "work", "task_id": "owned-k20"},
        "source": {"kind": "file", "local_files": ["fixture.json"]},
        "extract": {"mode": "json", "item_path": "$[*]"},
        "incremental": {"skip_unchanged": False},
        "ai": {"mode": "disabled"}, "egress": {"enabled": False}, "audit": {"chain_enabled": False},
        "updates": {"enabled": False, "notifications": {"enabled": False}},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False, "verify_jsonl": True,
                    "verify_records_csv": True, "retain_verified_previous": True},
    }, indent=2), encoding="utf-8")
    return path


def _snapshot(root):
    return {
        path.relative_to(root).as_posix(): (path.stat().st_mtime_ns, hashlib.sha256(path.read_bytes()).hexdigest())
        for path in root.rglob("*") if path.is_file()
    }


def test_equal_verified_business_output_is_not_republished(tmp_path, monkeypatch):
    config = _task(tmp_path, monkeypatch)
    source = tmp_path / "fixture.json"
    source.write_text('[{"amount":"29"},{"amount":"17.5"}]', encoding="utf-8")
    first = ApplicationService(config).run()
    assert first["status"] == "succeeded"
    output = tmp_path / "work" / "output"
    before = _snapshot(output)

    second = ApplicationService(config).run()
    assert second["status"] == "succeeded"
    outcome = second["export"].get("delivery_outcome")
    assert outcome == {"status": "not_published", "reason": "no_business_change",
                       "previous_run_id": first["run_id"]}
    assert _snapshot(output) == before
    assert read_verified_delivery(tmp_path / "work", first["run_id"]).records[0]["data"]["amount"] == "29"
    with pytest.raises(VerifiedDeliveryUnavailableError):
        read_verified_delivery(tmp_path / "work", second["run_id"])
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        assert state.export_commit(f"{second['run_id']}:export:default") is None
        assert state.checkpoint(second["run_id"], "export_input", f"{second['run_id']}:export:default") is None
        assert state.export_commit(f"{first['run_id']}:export:default")["status"] == "succeeded"

    source.write_text('[{"amount":"31"},{"amount":"17.5"}]', encoding="utf-8")
    third = ApplicationService(config).run()
    assert third["status"] == "succeeded"
    assert "files" in third["export"]
    assert read_verified_delivery(tmp_path / "work", third["run_id"]).records[0]["data"]["amount"] == "31"


def test_same_values_in_different_record_order_still_republishes(tmp_path, monkeypatch):
    config = _task(tmp_path, monkeypatch)
    source = tmp_path / "fixture.json"
    source.write_text('[{"amount":"29"},{"amount":"17.5"}]', encoding="utf-8")
    first = ApplicationService(config).run()
    assert first["status"] == "succeeded"
    source.write_text('[{"amount":"17.5"},{"amount":"29"}]', encoding="utf-8")
    second = ApplicationService(config).run()
    assert second["status"] == "succeeded"
    assert second["export"].get("delivery_outcome") is None
    assert "files" in second["export"]
    assert first["records"] == second["records"] == 2


def test_noop_comparison_uses_actual_export_order_not_rowid(tmp_path, monkeypatch):
    from omnicrawler.pipeline._exports import _unchanged_verified_delivery

    config = _task(tmp_path, monkeypatch)
    source = tmp_path / "fixture.json"
    source.write_text('[{"amount":"29"},{"amount":"17.5"}]', encoding="utf-8")
    first = ApplicationService(config).run()
    second = ApplicationService(config).run()
    assert second["export"]["delivery_outcome"]["reason"] == "no_business_change"
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        rows = state.rows("SELECT record_id, created_at FROM records WHERE run_id=? ORDER BY rowid", (second["run_id"],))
        state.conn.execute("UPDATE records SET created_at=? WHERE record_id=?", ("2999-01-01T00:00:00+00:00", rows[0]["record_id"]))
        state.conn.execute("UPDATE records SET created_at=? WHERE record_id=?", ("1999-01-01T00:00:00+00:00", rows[1]["record_id"]))
        state.conn.commit()
        # rowid order is still 29,17.5, but the real exporter order is now 17.5,29.
        assert _unchanged_verified_delivery(state, tmp_path / "work", second["run_id"]) is None
        assert second["run_id"] != first["run_id"]


def test_page_markdown_combo_bypasses_noop_shortcut(tmp_path, monkeypatch):
    config = _task(tmp_path, monkeypatch)
    raw = json.loads(config.read_text(encoding="utf-8"))
    raw["outputs"]["page_markdown"] = True
    config.write_text(json.dumps(raw), encoding="utf-8")
    source = tmp_path / "fixture.json"
    source.write_text('[{"amount":"29"},{"amount":"17.5"}]', encoding="utf-8")
    first = ApplicationService(config).run()
    second = ApplicationService(config).run()
    assert first["status"] == second["status"] == "succeeded"
    assert second["export"].get("delivery_outcome") is None
    assert "files" in second["export"]


def test_same_task_and_config_digest_noop_across_gui_snapshot_paths(tmp_path, monkeypatch):
    config = _task(tmp_path, monkeypatch)
    source = tmp_path / "fixture.json"
    source.write_text('[{"amount":"29"},{"amount":"17.5"}]', encoding="utf-8")
    second_config = config.with_name("gui-snapshot-second.json")
    second_config.write_bytes(config.read_bytes())
    first = ApplicationService(config).run()
    assert first["status"] == "succeeded"
    second = ApplicationService(second_config).run()
    assert second["status"] == "succeeded"
    assert second["export"].get("delivery_outcome") == {
        "status": "not_published", "reason": "no_business_change", "previous_run_id": first["run_id"],
    }


@pytest.mark.parametrize("explicit_task_id", [True, False])
def test_same_task_different_config_digest_still_publishes(tmp_path, monkeypatch, explicit_task_id):
    config = _task(tmp_path, monkeypatch)
    raw = json.loads(config.read_text(encoding="utf-8"))
    if not explicit_task_id:
        raw["project"].pop("task_id")
        config.write_text(json.dumps(raw), encoding="utf-8")
    source = tmp_path / "fixture.json"
    source.write_text('[{"amount":"29"},{"amount":"17.5"}]', encoding="utf-8")
    first = ApplicationService(config).run()
    assert first["status"] == "succeeded"
    second_config = config.with_name("gui-snapshot-different-digest.json")
    changed = json.loads(config.read_text(encoding="utf-8"))
    changed["outputs"]["verify_jsonl"] = False  # same rows and scope, different full config digest
    second_config.write_text(json.dumps(changed), encoding="utf-8")
    second = ApplicationService(second_config).run()
    assert second["status"] == "succeeded"
    assert second["export"].get("delivery_outcome") is None
    assert "files" in second["export"]


def test_same_task_and_digest_but_different_relative_input_directory_still_publishes(tmp_path, monkeypatch):
    first_dir = tmp_path / "one"
    first_dir.mkdir()
    config = _task(first_dir, monkeypatch)
    (first_dir / "fixture.json").write_text('[{"amount":"29"},{"amount":"17.5"}]', encoding="utf-8")
    first = ApplicationService(config).run()
    assert first["status"] == "succeeded"
    second_dir = tmp_path / "two"
    second_dir.mkdir()
    second_config = second_dir / "task.json"
    second_config.write_bytes(config.read_bytes())
    (second_dir / "fixture.json").write_text('[{"amount":"29"},{"amount":"17.5"}]', encoding="utf-8")
    second = ApplicationService(second_config).run()
    assert second["status"] == "succeeded"
    assert second["export"].get("delivery_outcome") is None
    assert "files" in second["export"]
    assert read_verified_delivery(second_dir / "work", second["run_id"]).records[0]["data"]["amount"] == "29"

