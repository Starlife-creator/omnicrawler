"""Opt-in offline proof of official plug-in installation, not activation or worker execution."""

from __future__ import annotations

import hashlib
import json
import os
import socket
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from omnicrawler import __version__
from omnicrawler.plugins.market_client import (
    catalog_entry_identity,
    download_and_verify,
    fetch_catalog_verified,
    verify_installed,
)

TRUST = Path(__file__).resolve().parents[2] / "configs" / "plugin_trust.pub.pem"


def _cases():
    source = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not source:
        return [pytest.param(None, marks=pytest.mark.skip(reason="set OMNI_TEST_MARKET_ROOT"), id="opt-in")]
    # Unverified JSON is used only to name cases. The test independently reads the
    # signed catalog, pins the exact selected entry and verifies the installed files.
    entries = json.loads((Path(source) / "catalog.json").read_bytes())["plugins"]
    ids = [entry["id"] for entry in entries]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("expected a nonempty set of distinct official plug-in IDs")
    cases = []
    for entry in sorted(entries, key=lambda row: row["id"]):
        compatible = Version(__version__) in SpecifierSet(entry["compatible_core"])
        scope = "install" if compatible else "reject-core"
        cases.append(pytest.param(entry["id"], id=f"{scope}-{entry['id']}-{entry['version']}"))
    return cases


@pytest.fixture(scope="module")
def official_market():
    market = Path(os.environ["OMNI_TEST_MARKET_ROOT"]).resolve()

    def no_network(*_args, **_kwargs):
        pytest.fail("local official package acceptance must not use the network")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket, "getaddrinfo", no_network)
        patch.setattr(socket.socket, "connect", no_network)
        patch.setattr(socket.socket, "connect_ex", no_network)
        catalog = fetch_catalog_verified(str(market), str(TRUST))
        rows = {entry["id"]: entry for entry in catalog["plugins"]}
        assert len(rows) == len(catalog["plugins"])
        yield market, rows


@pytest.mark.parametrize("plugin_id", _cases())
def test_current_signed_package_installation(plugin_id, official_market, tmp_path):
    market, entries = official_market
    entry = entries[plugin_id]
    root = tmp_path / "plugins"
    selected = catalog_entry_identity(entry)
    args = (plugin_id, str(market), root, str(TRUST))
    # Compute gate expectation independently of the installer. Do not fake a
    # later host version or use an older revision to make the current item pass.
    if Version(__version__) not in SpecifierSet(entry["compatible_core"]):
        with pytest.raises(ValueError) as rejected:
            download_and_verify(*args, expected_entry_sha256=selected)
        assert __version__ in str(rejected.value) and entry["compatible_core"] in str(rejected.value)
        assert not (root / plugin_id).exists()
        assert not root.exists() or {p.name for p in root.iterdir()} <= {".catalog-cache"}
        return

    installed = download_and_verify(*args, expected_entry_sha256=selected)
    assert installed == root / plugin_id / "plugin.py"
    assert verify_installed(root, plugin_id, str(TRUST)) == (True, "verified-package")
    manifest_bytes = (installed.parent / "package.manifest.json").read_bytes()
    assert hashlib.sha256(manifest_bytes).hexdigest() == entry["package_manifest_sha256"]
    manifest = json.loads(manifest_bytes)
    assert (manifest["package_type"], manifest["package_id"], manifest["version"]) == (
        "plugin", plugin_id, entry["version"],
    )
    assert manifest["creator_fingerprint"] == entry["creator_fingerprint"]
    content = installed.read_bytes()
    assert manifest["files"]["plugin.py"] == f"sha256:{hashlib.sha256(content).hexdigest()}"
    assert content == (market / entry["plugin_file"]).read_bytes()
