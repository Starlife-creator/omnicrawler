"""Non-PDF record ingress. The published-plugin cases require a signed local market.

Set OMNI_TEST_MARKET_ROOT to run the stock worker; an unsupported strict sandbox
must not turn into a fixture run. The always-on case covers just the host contract.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import ExtractedRecord, ProcessResult
from omnicrawler.pipeline import Pipeline
from omnicrawler.plugins.market_client import download_and_verify, verify_installed
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.plugin_application import PluginApplicationService
from omnicrawler.state import StateStore

PLUGIN = "csv-to-records"
FIXTURE = "csv-sample-producer"
DATA = b'sku,title\r\n0017,"Part, A"\r\nBZ,Second\r\n0017,"Part, A"\r\n'
EXPECTED = {"0017": "Part, A", "BZ": "Second"}


class _LocalRows:
    """A first-party fixture for ProcessResult, not the published CSV implementation."""

    def process(self, result):
        rows = csv.DictReader(io.StringIO(result.body.decode("ascii"), newline=""))
        return ProcessResult(records=[ExtractedRecord(result.final_url, "csv_row", row) for row in rows])


@pytest.fixture(autouse=True)
def _stock_environment(monkeypatch):
    # A developer override in the invoking shell must not turn a strict case green.
    monkeypatch.delenv("OMNICRAWL_ALLOW_UNSANDBOXED_PLUGIN", raising=False)
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)


def _task(tmp_path, mode, *, published):
    source = tmp_path / "parts.csv"
    source.write_bytes(DATA)
    task = tmp_path / "task.json"
    config = {
        "project": {"name": "csv-ingress", "root": ".", "workspace": "work"},
        "source": {"kind": "file", "local_files": [source.name]},
        "extract": {"mode": mode},
        "egress": {"enabled": False},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }
    if mode != "text":
        config["extract"].update(enrich=False, deduplicate_by=["sku"],
                                 fields={"sku": {"type": "text"}, "title": {"type": "text"}})
        config["updates"] = {"identity_fields": ["sku"]}
    if published:
        market = os.environ.get("OMNI_TEST_MARKET_ROOT")
        if not market:
            pytest.skip("Set OMNI_TEST_MARKET_ROOT for the stock signed CSV worker")
        trust = str(Path(__file__).resolve().parents[2] / "configs/plugin_trust.pub.pem")
        dest = tmp_path / "plugins_installed"
        download_and_verify(PLUGIN, market, dest, trust)
        valid, reason = verify_installed(dest, PLUGIN, trust)
        assert valid, reason
        service = PluginApplicationService(dest, trust)
        approved = service.authorize_activation(service.preview_activation(PLUGIN))
        assert not approved.permissions
        config["plugins"] = service.enable_project_plugin(
            {"signature_policy": "strict", "trust_public_key": trust}, approved,
        )
    task.write_text(json.dumps(config), encoding="utf-8")
    return task, source


def test_enabled_market_processor_does_not_replace_unselected_extraction(tmp_path):
    task, _ = _task(tmp_path, "text", published=True)
    result = ApplicationService(task).run()
    assert (result["status"], result["errors"]) == ("succeeded", 0)
    row, = _exported(result["export"]["files"]["jsonl"])
    assert row["record_type"] == "text" and "Part, A" in row["data"]["text"]


def _exported(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("published", [False, True], ids=["host-contract-fixture", "signed-market-strict"])
def test_selected_csv_processor_deduplicates_and_delivers_traceable_main_records(tmp_path, published):
    task, source = _task(tmp_path, PLUGIN if published else FIXTURE, published=published)
    app = ApplicationService(task)
    if published:
        result = app.run()
    else:
        with Pipeline(load_config(task)) as pipeline:
            pipeline.registry.register_processor(FIXTURE, lambda *_: _LocalRows())
            result = pipeline.run()
    assert (result["status"], result["errors"], result["records"]) == ("succeeded", 0, 2)
    run_id = result["run_id"]
    with StateStore(tmp_path / "work/state.sqlite3") as state:
        records = state.rows(
            "SELECT * FROM records WHERE run_id=? AND record_type='csv_row'", (run_id,),
        )
        response, = state.rows(
            "SELECT request_fingerprint, final_url, content_sha256 FROM responses WHERE run_id=?", (run_id,),
        )
        assert response["final_url"] == source.as_uri()
        assert response["content_sha256"] == hashlib.sha256(DATA).hexdigest()
        assert len(records) == 2 and {row["request_fingerprint"] for row in records} == {response["request_fingerprint"]}
        observations = state.rows("SELECT DISTINCT identity FROM entity_observations WHERE run_id=?", (run_id,))
        assert len(observations) == 2
        stored = [json.loads(row["data_json"]) for row in records]
        assert {row["sku"]: row["title"] for row in stored} == EXPECTED
    files = result["export"]["files"]
    rows = _exported(files["jsonl"])
    assert len(rows) == 2 and {(r["record_type"], r["source_url"]) for r in rows} == {("csv_row", source.as_uri())}
    assert {r["data"]["sku"]: r["data"]["title"] for r in rows} == EXPECTED
    with Path(files["csv"]).open(encoding="utf-8-sig", newline="") as stream:
        flat = list(csv.DictReader(stream))
    assert len(flat) == 2 and {row["sku"]: row["title"] for row in flat} == EXPECTED
    source.unlink()  # Re-export for this run must neither call the producer again nor duplicate rows.
    assert _exported(app.export(run_id)["files"]["jsonl"]) == rows
