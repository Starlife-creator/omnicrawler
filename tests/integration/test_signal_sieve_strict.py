"""Optional, cross-repository acceptance: temporary signatures, strict worker, no network."""
from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from omnicrawler.plugins import signing
from omnicrawler.plugins.identity import UserIdentity
from omnicrawler.plugins.package_manifest import (
    MAINTAINER_SIGNATURE_NAME,
    MANIFEST_NAME,
    sign_creator_package,
)
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.plugin_application import PluginApplicationService
from omnicrawler.state import StateStore


def test_signed_worker_distinguishes_article_no_match_and_required_failure(tmp_path):
    market = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not market:
        pytest.skip("set OMNI_TEST_MARKET_ROOT to a checkout containing the unsigned source candidate")
    name = "signal-sieve"
    version = "0.4.2"
    install = tmp_path / "plugins_installed"
    pkg = install / name
    shutil.copytree(Path(market) / "candidates/plugins" / name / version, pkg,
                    ignore=shutil.ignore_patterns("*.pyc", "__pycache__"))
    identity = UserIdentity("test", Ed25519PrivateKey.generate(), datetime.now(UTC))
    sign_creator_package(pkg, package_type="plugin", package_id=name, version=version,
                         identity=identity, legacy_target="plugin.py")
    private, public = signing.generate_keypair()
    (pkg / MAINTAINER_SIGNATURE_NAME).write_bytes(signing.sign_bytes((pkg / MANIFEST_NAME).read_bytes(), private))
    signing.sign_file(pkg / "plugin.py", private)
    trust = tmp_path / "trust.pub.pem"
    trust.write_bytes(public)
    service = PluginApplicationService(install, str(trust))
    approved = service.authorize_activation(service.preview_activation(name))
    assert not approved.permissions
    options = {"emit_diagnostics": True}
    config = {"project": {"name": "offline-signal", "workspace": "work"},
              "source": {"kind": "file", "local_files": ["source.html"]},
              "extract": {"extractor": name, "extractor_options": options},
              "plugins": service.enable_project_plugin({"signature_policy": "strict", "trust_public_key": str(trust),
                                                       "paths": ["plugins_installed/"]}, approved),
              "egress": {"enabled": False}, "updates": {"enabled": True, "revisit_completed": True},
              "outputs": {"jsonl": True, "csv": True, "xlsx": False}}
    report = tmp_path / "task.json"
    report.write_text(json.dumps(config), encoding="utf-8")
    html = tmp_path / "source.html"
    prose = "Observatory A compared measurements with Observatory B. Both sides preserved the original readings."
    html.write_text('<body class="vector-feature-main-menu-pinned-enabled"><header><nav>Noise</nav></header>'
                    f'<main><p>{prose}</p></main></body>', encoding="utf-8")
    first = ApplicationService(report).run()
    assert (first["status"], first["records"]) == ("succeeded", 1)
    out = tmp_path / "work" / "output"
    row, = [json.loads(line) for line in (out / "records.jsonl").read_text().splitlines()]
    assert row["record_type"] == "clean_article" and row["data"]["text"] == prose
    html.write_text("<nav>CONFIDENTIAL_FIXTURE_3291</nav>", encoding="utf-8")
    second = ApplicationService(report).run()
    assert second["status"] == "succeeded" and second["records"] == 0
    assert second["extraction_no_match"] == {"no_candidate_blocks": 1}
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        receipt, = state.rows("SELECT payload_json FROM stage_checkpoints WHERE run_id=? AND stage='extract'",
                              (second["run_id"],))
        payload = json.loads(receipt["payload_json"])
        assert payload["collection_state"] == "no_match"
        assert payload["extraction_diagnostic"] == {"reason": "no_candidate_blocks", "accepted_blocks": 0,
                                                   "candidate_blocks": 0}
        assert "CONFIDENTIAL_FIXTURE_3291" not in receipt["payload_json"]
        diff = compare_runs(state, first["run_id"], second["run_id"])
        assert diff["removed"] == 0 and diff["possibly_removed"] == 1
        assert "observations_unverified" in diff["deletion_confirmation_reasons"]
    # No-match may not be reused as evidence on the next byte-identical run.
    again = ApplicationService(report).run()
    assert again["extraction_no_match"] == {"no_candidate_blocks": 1}
    options["require_article"] = True
    report.write_text(json.dumps(config), encoding="utf-8")
    required = ApplicationService(report).run()
    assert required["status"] == "failed" and required["errors"] and required["records"] == 0
    with StateStore(tmp_path / "work" / "state.sqlite3") as state:
        err = state.rows("SELECT message FROM errors WHERE run_id=? AND stage='extract'", (required["run_id"],))
        assert any("article_not_extracted" in e["message"] and "CONFIDENTIAL_FIXTURE_3291" not in e["message"] for e in err)
