"""Optional cross-repo acceptance: exact candidate payload, real strict worker, real delivery.

Set OMNI_TEST_MARKET_ROOT to the candidate marketplace checkout to opt in.
A kernel without working OS confinement must fail this test, not downgrade it.
Only a throwaway local test signature is used; this is not a marketplace install.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord
from omnicrawler.pipeline.core import Pipeline
from omnicrawler.plugins import signing
from omnicrawler.services.application_service import ApplicationService


def test_application_export_205_uses_strict_candidate_and_preserves_last_good_delivery(tmp_path):
    root = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not root:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to run the signed source-candidate cross-repository gate")
    version = "1.2.1"
    src = Path(root) / "candidates" / "plugins" / "validate-items" / version / "plugin.py"
    source = src.read_bytes()
    plugin = tmp_path / "plugins_installed" / "validate-items" / "plugin.py"
    plugin.parent.mkdir(parents=True)
    plugin.write_bytes(source)
    private, public = signing.generate_keypair()
    trust = tmp_path / "fixture-key.pub.pem"
    trust.write_bytes(public)
    signing.sign_file(plugin, private)
    options = {"required": ["title", "n", "f"], "key_field": "key", "fail_on": []}
    task = tmp_path / "task.json"
    config = {
        "project": {"name": "strict-validate", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": ["https://fixture.invalid/"]},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        "egress": {"enabled": False},
        "plugins": {"signature_policy": "strict", "paths": ["plugins_installed"],
                    "enabled_market_plugins": ["validate-items"], "trust_public_key": str(trust),
                    "permission_grants": {"validate-items": {"version": version, "permissions": ["records:read"],
                                                              "artifact_sha256": hashlib.sha256(source).hexdigest()}},
                    "hook_options": {"validate-items": options}},
    }
    task.write_text(json.dumps(config), encoding="utf-8")
    cfg = load_config(task)
    url = "https://fixture.invalid/"
    request = CrawlRequest(url)
    duplicates = "private-key-duplicate"
    with Pipeline(cfg) as pipe:
        assert "before_export" in pipe.registry.hooks
        assert not pipe.registry.hooks.get("on_error")
        run_id = pipe.state.start_run("task", str(task))
        rows = [
            ExtractedRecord(url, "row", {"key": duplicates if i in (0, 204) else str(i),
                                        "title": "" if i == 203 else f"row-{i}", "n": 0, "f": False,
                                        "row_id": f"local-{i}"}) for i in range(205)
        ]
        assert pipe.state.save_records(run_id, request, rows) == 205
        other = pipe.state.start_run("other", str(task))
        pipe.state.save_records(other, request, [ExtractedRecord(url, "row", {"key": duplicates})])
    result = ApplicationService(task).export(run_id)
    reports = result["validation"]
    assert len(reports) == 1
    report = reports[0]
    assert report["total"] == 205 and report["counts"] == {"missing": 1, "duplicates": 1, "suspicious": 0}
    assert not report["ok"] and not report["fatal"] and duplicates not in json.dumps(report)
    out = cfg.workspace / "output"
    files = [out / "records.jsonl", out / "records.csv"]
    previous = [p.read_bytes() for p in files]
    actual = [json.loads(line)["data"] for line in previous[0].decode().splitlines()]
    ids = {f"local-{i}" for i in range(205)}
    assert {r["row_id"] for r in actual} == ids and len(actual) == 205
    assert all(r["n"] == 0 and r["f"] is False for r in actual)
    with files[1].open(encoding="utf-8-sig", newline="") as stream:
        assert {r["row_id"] for r in csv.DictReader(stream)} == ids

    options["fail_on"] = ["missing", "duplicates"]
    task.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="缺失 1，重复 1") as exc:
        ApplicationService(task).export(run_id)
    assert duplicates not in str(exc.value)
    assert [p.read_bytes() for p in files] == previous
