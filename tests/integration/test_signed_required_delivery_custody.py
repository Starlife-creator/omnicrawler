"""Two runs, one workspace: default custody, independent evidence, and a stock signed consumer."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from threading import Lock
from types import SimpleNamespace

import pytest

from omnicrawler.pipeline import core
from omnicrawler.plugins.plugin_subprocess_adapter import SubprocessExporterAdapter
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _ids(path):
    return [json.loads(line)["data"]["id"] for line in path.read_text(encoding="utf-8").splitlines()]


def _task(root, label, plugin, settings, *, valid=True, optional=False, verify_jsonl=False):
    source = root / (label + ".json")
    row = {"id": label, "title": "Fixture " + label, "content_text": "Local " + label}
    source.write_text(json.dumps([row]), encoding="utf-8")
    config = {
        "project": {"name": "custody-fixture", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": "json", "item_path": "$[*]", "fields": {k: {"path": k} for k in row}},
        "egress": {"enabled": False}, "plugins": settings,
        "outputs": {
            "xlsx": False, "plugin_exporters": [plugin], "optional_plugin_exporters": [plugin] if optional else [],
            "exporter_options": {plugin: {"format": "json", "channel": {"title": "Local fixture"} if valid else {},
                                         "name": f"custody-{label}.feed.json"}},
        },
    }
    if verify_jsonl:
        config["outputs"]["verify_jsonl"] = True
    task = root / "task.json"
    task.write_text(json.dumps(config), encoding="utf-8")
    return ApplicationService(task)


def _fixtures(monkeypatch, *, in_process=False):
    """No actual worker here: test host decisions on every platform; signed test below supplies a real worker."""
    from omnicrawler.services import offline_dependency_resolution
    # The exporter is supplied by the registry spy below, not by an installed market package.
    monkeypatch.setattr(offline_dependency_resolution, "resolve_local_dependencies",
                        lambda config, **kwargs: {"dependencies": []})
    build = core.build_registry
    def registry(*args, **kwargs):
        reg = build(*args, **kwargs)
        def feed(cfg, state, run, options):
            if in_process:
                observed = _ids(cfg.workspace / "output" / "records.jsonl")
            else:
                observed = [json.loads(row["data_json"])["id"] for row in
                            state.rows("SELECT data_json FROM records WHERE run_id=?", (run,))]
            if not options["channel"].get("title"):
                raise ValueError("fixture requires a title")
            path = cfg.workspace / "output" / options["name"]
            path.write_text(json.dumps({"items": [{"id": value} for value in observed]}), encoding="utf-8")
            return {"count": len(observed), "artifact": {"sha256": _sha(path)}}
        if in_process:
            reg.register_exporter("fixture-feed", feed)
        else:
            host = SimpleNamespace(permissions={"records:read", "artifacts:write"}, _call_lock=Lock(),
                                   invalidate_broker=lambda: None, close=lambda: None)
            def call(operation, payload):
                assert operation == "exporter.export"
                return feed(host._config, host._state_store, payload["run_id"], payload["options"])
            host.call = call
            reg.register_exporter("fixture-feed", SubprocessExporterAdapter(host))
        return reg
    monkeypatch.setattr(core, "build_registry", registry)
    return "fixture-feed", {}


def _check_three_runs(tmp_path, plugin, settings):
    output = tmp_path / "work/output"
    first = _task(tmp_path, "A", plugin, settings).run()
    assert first["status"] == "succeeded" and first["export"]["delivery_outcome"]["status"] == "succeeded"
    assert _ids(output / "records.jsonl") == ["A"]
    old_feed, = output.rglob("custody-A.feed.json")
    assert _sha(old_feed) == first["export"]["plugin_exporters"][plugin]["artifact"]["sha256"]
    products = [output / name for name in ("records.csv", "records.jsonl", "summary.json")] + [old_feed]
    originals = [_sha(path) for path in products]

    with pytest.raises((ValueError, RuntimeError)):
        _task(tmp_path, "B", plugin, settings, valid=False).run()
    assert [_sha(path) for path in products] == originals
    assert not list(output.rglob("custody-B.feed.json"))
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        failed, = state.rows("SELECT run_id,summary_json FROM runs WHERE status='failed'")
        run_id = failed["run_id"]
        exported = json.loads(failed["summary_json"])["export"]
        failure = exported["delivery_outcome"]["exporters"][plugin]
        assert failure["required"] is True and failure["status"] == "failed" and failure["reason"]
        receipt = state.export_commit(f"{run_id}:export:default")
        assert receipt["status"] == "succeeded" and state.export_receipt_status(f"{run_id}:export:{plugin}") == "failed"
        assert receipt["result"]["files"] == exported["files"]
    own = Path(exported["files"]["jsonl"])
    assert own.parent.parent == output / "delivery-attempts" and _ids(own) == ["B"]
    assert json.loads(Path(exported["files"]["summary"]).read_bytes())["run_id"] == run_id
    assert json.loads((output / "pipeline_summary.json").read_bytes())["run_id"] == run_id
    assert json.loads((output / "summary.json").read_bytes())["run_id"] == first["run_id"]

    last = _task(tmp_path, "C", plugin, settings).run()
    assert last["status"] == "succeeded" and last["export"]["delivery_outcome"]["status"] == "succeeded"
    assert _ids(output / "records.jsonl") == ["C"] and _ids(own) == ["B"]
    assert json.loads((output / "summary.json").read_bytes())["run_id"] == last["run_id"]
    current_feed, = output.rglob("custody-C.feed.json")
    assert _sha(current_feed) == last["export"]["plugin_exporters"][plugin]["artifact"]["sha256"]
    assert [row["id"] for row in json.loads(current_feed.read_bytes())["items"]] == ["C"]
    assert _sha(old_feed) == originals[-1]
    current_primary = Path(last["export"]["files"]["jsonl"])
    assert current_primary != output / "records.jsonl" and _sha(current_primary) == _sha(output / "records.jsonl")


def test_state_only_exporter_host_custody(tmp_path, monkeypatch):
    plugin, settings = _fixtures(monkeypatch)
    _check_three_runs(tmp_path, plugin, settings)


def test_incomplete_private_jsonl_is_not_receipted_or_promoted(tmp_path, monkeypatch):
    from omnicrawler.pipeline import exporters

    plugin, settings = _fixtures(monkeypatch)
    first = _task(tmp_path, "A", plugin, settings, verify_jsonl=True).run()
    original = {Path(p): Path(p).read_bytes() for p in first["export"]["files"].values()}
    report = exporters.build_quality_report

    def lose_record(*args, **kwargs):
        result = report(*args, **kwargs)
        path = kwargs["output_dir"] / "records.jsonl"
        assert path.parent.parent.parent.name == "delivery-attempts"
        assert _ids(path) == ["B"]
        path.write_bytes(b"")
        return result

    monkeypatch.setattr(exporters, "build_quality_report", lose_record)
    with pytest.raises(ValueError, match=r"records\.jsonl.*第 1 行"):
        _task(tmp_path, "B", plugin, settings, verify_jsonl=True).run()
    assert first["export"]["delivery"]["jsonl_readback"] == {"status": "matched", "records": 1}
    assert all(path.read_bytes() == data for path, data in original.items())
    assert not list((tmp_path / "work/output").rglob("custody-B.feed.json"))
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        failed, = state.rows("SELECT run_id FROM runs WHERE status='failed'")
        key = f"{failed['run_id']}:export:default"
        assert state.export_receipt_status(key) == "failed"


def test_published_required_feed_custody_after_success(tmp_path, monkeypatch):
    configured = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not configured:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to run the published signed package with the strict worker")
    from omnicrawler.plugins.market_client import download_and_verify, verify_installed
    from omnicrawler.services.plugin_application import PluginApplicationService
    market = Path(configured)
    installed = tmp_path / "plugins_installed"
    plugin = "feed-builder"
    trust = str(Path(__file__).resolve().parents[2] / "configs/plugin_trust.pub.pem")
    monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    download_and_verify(plugin, str(market), installed, trust)
    valid, reason = verify_installed(installed, plugin, trust)
    assert valid, reason
    service = PluginApplicationService(installed, trust)
    grant = service.authorize_activation(service.preview_activation(plugin))
    assert set(grant.permissions) == {"records:read", "artifacts:write"}
    settings = service.enable_project_plugin({"signature_policy": "strict", "trust_public_key": trust}, grant)
    _check_three_runs(tmp_path, plugin, settings)


@pytest.mark.parametrize("legacy", [True, False])
def test_first_failure_and_existing_public_file_consumers_still_see_current_primary(tmp_path, monkeypatch, legacy):
    plugin, settings = _fixtures(monkeypatch, in_process=legacy)
    output = tmp_path / "work/output"
    with pytest.raises((ValueError, RuntimeError)):
        _task(tmp_path, "FirstFail", plugin, settings, valid=False).run()
    assert _ids(output / "records.jsonl") == ["FirstFail"]
    assert not (output / "delivery-attempts").exists()
    assert _task(tmp_path, "Success", plugin, settings).run()["status"] == "succeeded"
    if legacy:
        # This in-process exporter actually reads the public JSONL. Never silently give it a stale view.
        report = _task(tmp_path, "Next", plugin, settings).run()
        assert report["status"] == "succeeded"
        artifact, = output.rglob("custody-Next.feed.json")
        assert json.loads(artifact.read_bytes())["items"] == [{"id": "Next"}]
    report = _task(tmp_path, "Optional", plugin, settings, valid=False, optional=True).run()
    assert report["status"] == "partial_success" and _ids(output / "records.jsonl") == ["Optional"]
    assert not (output / "delivery-attempts").exists()
