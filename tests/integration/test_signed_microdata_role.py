"""Verified marketplace role selection with local HTML; no signed fixture regeneration or relaxed worker."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from omnicrawler import __version__
from omnicrawler.plugins.market_client import download_and_verify, fetch_catalog_verified, verify_installed
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.plugin_application import PluginApplicationService
from omnicrawler.state import StateStore

HOST = Path(__file__).resolve().parents[2]
MARKET = Path(os.environ.get("OMNI_TEST_MARKET_ROOT") or HOST.parent / "OmniCrawler-market")
TRUST = str(HOST / "configs" / "plugin_trust.pub.pem")
PLUGIN = "microdata-to-records"
POSITIVE = (
    '<article itemscope itemtype="https://schema.org/Product">'
    '<span itemprop="name">Scope Probe</span><meta itemprop="sku" content="SKU-A37"></article>'
)
# The same product remains visible: absence of semantic markup is not proof that it was deleted.
EMPTY = "<article><span>Scope Probe</span><span>SKU-A37</span></article>"


@pytest.fixture(scope="module")
def published():
    if not (MARKET / "catalog.json").is_file():
        pytest.skip("requires the sibling signed marketplace")
    return {e["id"]: e for e in fetch_catalog_verified(str(MARKET), TRUST)["plugins"]}


@pytest.fixture
def task(tmp_path, published):
    entry = published[PLUGIN]
    assert {"processor", "parser"} <= set(entry["plugin_types"])
    target = tmp_path / "plugins_installed"
    download_and_verify(PLUGIN, str(MARKET), target, TRUST)
    assert verify_installed(target, PLUGIN, TRUST)[0]
    service = PluginApplicationService(target, TRUST)
    approval = service.authorize_activation(service.preview_activation(PLUGIN))
    assert not approval.permissions
    plugins = service.enable_project_plugin(
        {"signature_policy": "strict", "trust_public_key": TRUST, "paths": ["plugins_installed"]}, approval
    )

    def make(selection):
        source = tmp_path / "source.html"
        config = tmp_path / "task.json"
        config.write_text(
            json.dumps(
                {
                    "project": {"name": "signed-role", "workspace": "work"},
                    "source": {"kind": "file", "local_files": [source.name]},
                    "extract": {selection: PLUGIN},
                    "plugins": plugins,
                    "egress": {"enabled": False},
                    "updates": {"enabled": True, "revisit_completed": True},
                    "outputs": {"jsonl": True, "csv": False, "xlsx": False},
                }
            ),
            encoding="utf-8",
        )
        return ApplicationService(config), source, tmp_path / "work"

    return make


def test_signal_sieve_respects_current_catalog_and_actual_host(tmp_path, published):
    ident = "signal-sieve"
    entry = published[ident]
    assert "extractor" in entry["plugin_types"]
    dest = tmp_path / "plugins_installed"
    if Version(__version__) in SpecifierSet(entry["compatible_core"]):
        download_and_verify(ident, str(MARKET), dest, TRUST)
        assert verify_installed(dest, ident, TRUST)[0]
    else:
        with pytest.raises(ValueError) as exc:
            download_and_verify(ident, str(MARKET), dest, TRUST)
        assert __version__ in str(exc.value) and entry["compatible_core"] in str(exc.value)
        assert not (dest / ident).exists()


def test_selecting_undeclared_extractor_fails_not_silent_empty(task, published):
    if "extractor" in published[PLUGIN]["plugin_types"]:
        pytest.skip("this catalog now declares the extractor role; the negative fixture changed")
    service, source, work = task("extractor")
    source.write_text(POSITIVE, encoding="utf-8")
    result = service.run()
    assert (result["status"], result["records"], result["errors"]) == ("failed", 0, 1)
    with StateStore(work / "state.sqlite3") as state:
        (error,) = state.rows("SELECT stage,message FROM errors WHERE run_id=?", (result["run_id"],))
    assert error["stage"] == "extract" and f"Unknown extractor plugin: {PLUGIN}" in error["message"]


@pytest.mark.parametrize("selection", ["mode", "parser"], ids=["processor", "parser"])
def test_declared_microdata_role_delivers_then_accepts_page_without_markup(task, selection, record_property):
    service, source, work = task(selection)
    source.write_text(POSITIVE, encoding="utf-8")
    first = service.run()
    with StateStore(work / "state.sqlite3") as state:
        errors = state.rows("SELECT stage,message FROM errors WHERE run_id=?", (first["run_id"],))
    if (
        len(errors) == 1
        and errors[0]["stage"] == "extract"
        and errors[0]["message"].startswith("RuntimeError: E_UNSUPPORTED_ENV:")
    ):
        # A genuine invocation was attempted. Do not retry with degraded isolation.
        pytest.skip("strict worker unsupported on this host; plugin behavior not established")
    assert (first["status"], first["records"], first["errors"]) == ("succeeded", 1, 0), errors
    export = Path(first["export"]["files"]["jsonl"])
    (row,) = [json.loads(line) for line in export.read_text(encoding="utf-8").splitlines()]
    assert row["record_type"] == "Product"
    assert (row["data"]["sku"], row["data"]["name"]) == ("SKU-A37", "Scope Probe")

    source.write_text(EMPTY, encoding="utf-8")
    second = service.run()
    assert (second["status"], second["records"], second["errors"]) == ("succeeded", 0, 0)
    with StateStore(work / "state.sqlite3") as state:
        (check,) = state.rows(
            "SELECT status,payload_json FROM stage_checkpoints WHERE stage='extract' AND run_id=?",
            (second["run_id"],),
        )
        receipt = json.loads(check["payload_json"])
        assert check["status"] == "succeeded" and receipt["records"] == 0
        delta = compare_runs(state, first["run_id"], second["run_id"])
        record_property(
            "role_empty_comparison",
            json.dumps(
                {
                    "selection": selection,
                    "collection_state": receipt.get("collection_state"),
                    "removed": delta["removed"],
                    "possibly_removed": delta["possibly_removed"],
                    "deletion_confirmation_reasons": delta["deletion_confirmation_reasons"],
                },
                sort_keys=True,
            ),
        )
        assert receipt["collection_state"] == "no_match"
        assert delta["removed"] == 0 and delta["possibly_removed"] == 1
        assert "observations_unverified" in delta["deletion_confirmation_reasons"]
