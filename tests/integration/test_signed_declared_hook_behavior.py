"""Real declared callbacks from official local packages, with only synthetic file inputs.

Requires OMNI_TEST_MARKET_ROOT pointing at the public, already-signed checkout
and a functioning stock strict worker. No external endpoint or test signing.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.pipeline.core import Pipeline
from omnicrawler.plugins import market_client
from omnicrawler.plugins.plugin_registry import Registry
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.plugin_application import PluginApplicationService
from omnicrawler.state import StateStore


def _selected(root, plugin_id, version, permissions):
    location = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not location:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to exercise the published package")
    if os.environ.get("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", "").strip().lower() not in {"", "0", "false", "no", "off"}:
        pytest.fail("The official callback proof requires the stock strict worker")
    if os.environ.get("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "").strip().lower() not in {"", "strict"}:
        pytest.fail("The official callback proof requires strict signatures")
    market = str(Path(location).resolve())
    trust = str(Path(__file__).resolve().parents[2] / "configs/plugin_trust.pub.pem")
    dest = root / "plugins_installed"
    catalog = market_client.fetch_catalog_verified(market, trust)
    entry, = (row for row in catalog["plugins"] if row["id"] == plugin_id)
    assert entry["version"] == version
    market_client.download_and_verify(
        plugin_id, market, dest, trust, expected_entry_sha256=market_client.catalog_entry_identity(entry),
    )
    verified, reason = market_client.verify_installed(dest, plugin_id, trust)
    assert verified, reason
    service = PluginApplicationService(dest, trust)
    activation = service.authorize_activation(service.preview_activation(plugin_id))
    assert activation.artifact_sha256 == entry["package_manifest_sha256"]
    assert set(activation.permissions) == set(permissions)
    return service.enable_project_plugin(
        {"paths": [dest.name], "trust_public_key": trust, "signature_policy": "strict"}, activation,
    )


def _task(root, settings):
    task = root / "task.json"
    config = {
        "project": {"name": "published-declared-hook", "workspace": "work"},
        "source": {"kind": "file", "local_files": ["items.json"]},
        "extract": {"mode": "json", "item_path": "$[*]", "enrich": False,
                    "fields": {"label": {"path": "label", "type": "text"}}},
        "egress": {"enabled": False},
        "plugins": settings,
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }
    task.write_text(json.dumps(config), encoding="utf-8")
    return task, config


def test_signed_validate_items_reads_only_selected_run_and_blocks_before_delivery(tmp_path):
    settings = _selected(tmp_path, "validate-items", "1.2.2", {"records:read"})
    opts = {"required": ["title", "n", "f"], "key_field": "key", "fail_on": []}
    settings["hook_options"] = {"validate-items": opts}
    task, config = _task(tmp_path, settings)
    source = tmp_path / "items.json"
    source.write_text("[]", encoding="utf-8")
    url = source.resolve().as_uri()
    request = CrawlRequest(url)
    with Pipeline(load_config(task)) as pipe:
        assert set(pipe.registry.hooks) == {"before_export"}
        run = pipe.state.start_run("current", str(task))
        other = pipe.state.start_run("other", str(task))
        rows = [
            ExtractedRecord(url, "example", {"id": i, "key": "repeated" if i in (0, 204) else str(i),
                                           "title": "" if i == 201 else f"Item {i}", "n": 0, "f": False})
            for i in range(205)
        ]
        assert pipe.state.save_records(run, request, rows) == 205
        assert pipe.state.save_records(other, request, [ExtractedRecord(url, "example", {"id": -1})]) == 1

    result = ApplicationService(task).export(run)
    report, = result["validation"]
    assert report["total"] == 205 and report["counts"] == {"missing": 1, "duplicates": 1, "suspicious": 0}
    assert report["ok"] is False and report["fatal"] is False
    output = tmp_path / "work" / "output"
    primary = (output / "records.jsonl", output / "records.csv")
    previous = [file.read_bytes() for file in primary]
    expected = set(range(205))
    assert {json.loads(line)["data"]["id"] for line in previous[0].splitlines()} == expected
    with primary[1].open(encoding="utf-8-sig", newline="") as csv_stream:
        assert {int(row["id"]) for row in csv.DictReader(csv_stream)} == expected

    opts["fail_on"] = ["missing", "duplicates"]
    task.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="缺失 1，重复 1"):
        ApplicationService(task).export(run)
    assert [file.read_bytes() for file in primary] == previous


def test_signed_tideprint_classifies_repeated_file_from_persistent_state(tmp_path, monkeypatch):
    settings = _selected(tmp_path, "tideprint-gate", "0.4.3", {"state:read", "state:write"})
    task, _ = _task(tmp_path, settings)
    source = tmp_path / "items.json"

    # Observe the real dispatcher's return after it ran the actual callback.
    # No plugin callback, worker, state service or fetcher is replaced.
    original = Registry.emit
    # ★ 2026-12-09：补注解（观测用字典，运行时形态不变）。
    events: dict[str, list[Any]] = {}

    def observe(self, event, **kwargs):
        results = original(self, event, **kwargs)
        events.setdefault(event, []).extend(results)
        return results

    monkeypatch.setattr(Registry, "emit", observe)
    prior = None
    for label, status in (("first", "new"), ("first", "unchanged"), ("updated", "changed")):
        source.write_bytes(json.dumps([{"label": label}]).encode("utf-8"))
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        events.clear()
        result = ApplicationService(task).run()
        assert result["status"] == "succeeded" and result["errors"] == 0
        before, = events["before_run"]
        assert before["status"] == "ready"
        advice, = events["before_fetch"]
        if prior is None:
            assert not advice.get("fetch_advice")
        else:
            assert advice["fetch_advice"]["action"] == "conditional_revalidate"
        after, = events["after_fetch"]
        delta = after["persistent_change"]
        assert (delta["status"], delta["sha256"], delta["previous_sha256"]) == (status, digest, prior)
        assert delta["persisted"] is True and delta["scope"] == "persistent_host_state"
        summary, = events["after_run"]
        assert summary["persistent_counts"][status] == 1
        assert summary["scope"] == "persistent_host_state"
        with StateStore(tmp_path / "work" / "state.sqlite3") as db:
            persisted, = db.rows("SELECT value_json FROM plugin_state WHERE plugin_id=?", ("tideprint-gate",))
            assert json.loads(persisted["value_json"])["sha256"] == digest
        prior = digest
