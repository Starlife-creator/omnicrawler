"""Opt-in, fully local, no-network acceptance for the *published* Feed package via stock worker.

Set OMNI_TEST_MARKET_ROOT to the signed official marketplace checkout (feed-builder >=1.0.2).
No policy override, publisher key, fixture signing, fake exporter, or external URL is needed.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path

import pytest

from omnicrawler.cli._main import main
from omnicrawler.plugins.market_client import download_and_verify, verify_installed
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.plugin_application import PluginApplicationService
from omnicrawler.state import StateStore


def test_published_feed_failure_and_cli_only_retry(tmp_path, capsys):
    target = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not target:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT for signed marketplace worker acceptance")
    root = Path(target).resolve()
    plugin = "feed-builder"
    trust = str(root / "keys/plugin_trust.pub.pem")
    dest = tmp_path / "plugins_installed"
    download_and_verify(plugin, str(root), dest, trust)
    valid, reason = verify_installed(dest, plugin, trust)
    assert valid, reason
    registry = PluginApplicationService(dest, trust)
    approved = registry.authorize_activation(registry.preview_activation(plugin))
    assert set(approved.permissions) == {"records:read", "artifacts:write"}
    source = tmp_path / "items.json"
    fields = ["id", "title", "content_text"]
    rows = [{key: f"{value}-{key}" for key in fields} for value in ("one", "two")]
    source.write_text(json.dumps(rows))
    options = {"format": "json", "channel": {}, "name": "optional.feed.json"}
    config = {
        "project": {"name": "signed-feed", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {key: {"path": key} for key in fields}},
        "egress": {"enabled": False},
        "plugins": registry.enable_project_plugin({"signature_policy": "strict", "trust_public_key": trust}, approved),
        "outputs": {"xlsx": False, "plugin_exporters": [plugin], "optional_plugin_exporters": [plugin],
                    "exporter_options": {plugin: options}},
    }
    task = tmp_path / "task.json"
    task.write_text(json.dumps(config))
    app = ApplicationService(task)
    run = app.run()
    run_id = run["run_id"]
    assert run["status"] == "partial_success" and run["records"] == 2
    assert run["export"]["delivery_outcome"]["exporters"][plugin]["status"] == "failed"
    output = tmp_path / "work/output"
    assert not list(output.rglob("optional.feed.json"))
    actual = [json.loads(s)["data"] for s in (output / "records.jsonl").read_text().splitlines()]
    assert sorted(row["id"] for row in actual) == sorted(row["id"] for row in rows)
    with (output / "records.csv").open(encoding="utf-8-sig", newline="") as stream:
        assert sorted(row["id"] for row in csv.DictReader(stream)) == sorted(row["id"] for row in rows)
    stable = [output / n for n in ("records.csv", "records.jsonl", "pipeline_summary.json")]
    before = [hashlib.sha256(p.read_bytes()).hexdigest() for p in stable]
    source.unlink()  # A successful retry cannot have depended on recrawling.
    options["channel"] = {"title": "Fixture feed"}
    task.write_text(json.dumps(config))
    capsys.readouterr()
    try:
        main(["export", "-c", str(task), "--run-id", run_id, "--retry-exporter", plugin, "--json"])
    except SystemExit as exc:
        assert exc.code == 0
    reply = json.loads(capsys.readouterr().out)
    assert reply["delivery_outcome"]["scope"] == "retry"
    receipt = reply["plugin_exporters"][plugin]
    assert receipt["count"] == 2
    artifact, = output.rglob("optional.feed.json")
    assert hashlib.sha256(artifact.read_bytes()).hexdigest() == receipt["artifact"]["sha256"]
    feed = json.loads(artifact.read_bytes())
    assert {k["id"]: k["content_text"] for k in feed["items"]} == {k["id"]: k["content_text"] for k in rows}
    assert [hashlib.sha256(p.read_bytes()).hexdigest() for p in stable] == before
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        assert state.latest_run()["status"] == "partial_success"
        assert state.export_commit(f"{run_id}:export:{plugin}")["status"] == "succeeded"
