"""Offline acceptance of published template CLI delivery, not a real crawl or plugin run."""

from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import socket
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any

import pytest
import yaml
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from omnicrawler import __version__
from omnicrawler.cli._main import main
from omnicrawler.plugins import market_client
from omnicrawler.plugins.market_client import fetch_catalog_verified, verify_installed_template

HOST = Path(__file__).resolve().parents[3]
MARKET = HOST.parent / "OmniCrawler-market"
TRUST = HOST / "configs" / "plugin_trust.pub.pem"

# Values exercise template binding; none of these URLs is contacted. Update this
# table if a new catalog entry needs a new kind of required parameter.
SAMPLES = {
    "category_name": "Science",
    "cik": "0000123456",
    "contact_email": "test@example.invalid",
    "content_type": "article",
    "country": "US",
    "from_date": "2024-01-01",
    "until_date": "2024-01-02",
    "geojson_file": "sample.geojson",
    "indicator": "SP.POP.TOTL",
    "last_offset": "0",
    "latitude": "0",
    "longitude": "0",
    "owner": "example",
    "package_name": "example",
    "pub_start": "2024-01-01T00:00:00.000",
    "pub_end": "2024-01-02T00:00:00.000",
    "query": "water",
    "repository": "demo",
    "search": "sample",
    "sparql": "SELECT ?s WHERE { ?s ?p ?o } LIMIT 1",
    "start_time": "2024-01-01",
    "stops_file": "stops.txt",
    "subject": "science",
    "tagged": "python",
    "term": "science",
    "year": "2024",
}


#: A credential reference used as an exact config value (``secret://<name>``), not prose.
_SECRET_REF = re.compile(r"secret://([A-Za-z0-9_.-]+)")


def _secret_refs(document):
    """Credential names a template binds as exact ``secret://<name>`` config values."""
    if isinstance(document, str):
        match = _SECRET_REF.fullmatch(document.strip())
        return [match.group(1)] if match else []
    if isinstance(document, dict):
        return [name for value in document.values() for name in _secret_refs(value)]
    if isinstance(document, list):
        return [name for value in document for name in _secret_refs(value)]
    return []


def _secret_env(name):
    """Environment variable the host reads for a credential name (independent of its own helper)."""
    return "OMNICRAWL_SECRET_" + re.sub(r"[^A-Za-z0-9]", "_", name).upper()


def _catalog_ids():
    path = MARKET / "catalog.json"
    if not path.is_file():
        return [
            pytest.param(
                None, marks=pytest.mark.skip(reason="requires sibling signed marketplace"), id="no-market"
            )
        ]
    ids = [entry["id"] for entry in json.loads(path.read_bytes())["templates"]]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("expected nonempty marketplace with unique template IDs")
    return sorted(ids)


@pytest.fixture(scope="module")
def trusted_entries():
    return {entry["id"]: entry for entry in fetch_catalog_verified(str(MARKET), str(TRUST))["templates"]}


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Never consult the operator's real credential store. A template may validate
    # a reference during render, but validation isn't permission to use a live key.
    monkeypatch.setitem(sys.modules, "keyring", None)
    monkeypatch.setenv("OMNICRAWL_SECRET_STORE_PATH", str(tmp_path / "empty.store"))
    monkeypatch.delenv("OMNICRAWL_SECRET_OPENAQ_API_KEY", raising=False)
    monkeypatch.delenv("OMNICRAW_SECRET_OPENAQ_API_KEY", raising=False)

    def deny(*_args, **_kwargs):
        pytest.fail("file-based template install/list/render must not use the network")

    for owner, name in ((socket, "getaddrinfo"), (socket.socket, "connect"), (socket.socket, "connect_ex")):
        monkeypatch.setattr(owner, name, deny)
    return tmp_path


def cli(*args: str, success: bool = True) -> Any:
    out, err = io.StringIO(), io.StringIO()
    code: str | int | None = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            main(["templates", *args])
        except SystemExit as exc:
            code = exc.code
    if not success:
        assert code != 0, out.getvalue()
        return err.getvalue() + out.getvalue()
    assert code == 0, err.getvalue()
    return json.loads(out.getvalue())


def _listed(ident):
    result = cli("list", "--query", ident)
    return [row for group in result["categories"].values() for row in group if row["id"] == ident]


@pytest.mark.parametrize("ident", _catalog_ids())
def test_signed_template_cli_delivery(ident, trusted_entries, offline, monkeypatch):
    entry = trusted_entries[ident]
    root = offline
    config = root / "task.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "project": {"name": "offline-cli"},
                "source": {"kind": "rest", "seeds": ["https://example.invalid/"]},
                "plugins": {"catalog_url": str(MARKET), "trust_public_key": str(TRUST)},
            }
        ),
        encoding="utf-8",
    )
    version = entry["version"]
    install = ("install", ident, "-c", str(config), "--expect-version", version)
    dest = root / "templates_installed"
    # Independent comparison: the current official catalog uses PEP440-compatible
    # ranges. Never falsify the running core version to make a sample install.
    if Version(__version__) not in SpecifierSet(entry["compatible_core"]):
        message = cli(*install, success=False)
        assert entry["compatible_core"] in message and __version__ in message
        assert not (dest / ident).exists()
        assert not _listed(ident)
        return

    receipt = cli(*install)
    installed = Path(receipt["installed"])
    assert receipt["verified"] is True and receipt["version"] == version and receipt["id"] == ident
    assert installed == dest / ident / "template.yaml"
    assert installed.read_bytes() == (MARKET / entry["template_file"]).read_bytes()
    assert verify_installed_template(dest, ident, str(TRUST))[0]
    if entry.get("package_manifest_file"):
        manifest = installed.parent / "package.manifest.json"
        assert hashlib.sha256(manifest.read_bytes()).hexdigest() == entry["package_manifest_sha256"]
    else:
        assert not (installed.parent / "package.manifest.json").exists()
    metadata = yaml.safe_load(installed.read_bytes())["template"]
    assert (metadata["id"], metadata["version"]) == (ident, version)
    (listed,) = _listed(ident)
    if "required_plugins" in metadata:
        assert listed["required_plugins"] == metadata["required_plugins"]
        listing = (installed.parent / "listing.md").read_text(encoding="utf-8")
        for requirement in metadata["required_plugins"]:
            assert requirement["id"] in listing and requirement.get("version", "") in listing
    else:
        assert "required_plugins" not in listed

    setters = []
    for name, spec in metadata.get("placeholders", {}).items():
        if not spec.get("required") or "default" in spec:
            continue
        sample = "https://example.invalid/sample" if name.endswith("_url") else SAMPLES[name]
        setters.extend(["--set", f"{name}={sample}"])
    target = root / "rendered.yaml"
    # A template that names a credential must refuse to render without one, and must
    # keep the `secret://` reference (never the value) once a fixture credential is
    # configured. Names come from the installed bytes, so a newly eligible signed
    # template needs no new special case here.
    secrets = sorted(set(_secret_refs(yaml.safe_load(installed.read_bytes()))))
    for name in secrets:
        env_name = _secret_env(name)
        monkeypatch.delenv(env_name, raising=False)
        monkeypatch.delenv(env_name.replace("OMNICRAWL_", "OMNICRAW_", 1), raising=False)
        failure = cli("render", ident, *setters, "-o", str(target), success=False)
        assert name in failure and env_name in failure and not target.exists()
        monkeypatch.setenv(env_name, "fixture-only-no-network")
    result = cli("render", ident, *setters, "-o", str(target))
    assert Path(result["created"]) == target
    rendered = target.read_bytes()
    for name in secrets:
        assert f"secret://{name}".encode() in rendered
    assert b"fixture-only-no-network" not in rendered
    stored = yaml.safe_load(rendered)
    binding = stored["project"]["template_binding"]
    assert (binding["template_id"], binding["template_version"]) == (ident, version)
    assert binding["historical_reference_only"] is True
    assert not (root / "plugins_installed").exists()  # discovery isn't auto-install or execution



def test_template_install_receipt_records_verified_catalog_content(offline):
    if not (MARKET / "catalog.json.sig").is_file():
        pytest.skip("requires sibling signed marketplace")
    ident = "geodata/market/local-geojson"
    raw = (MARKET / "catalog.json").read_bytes()
    verified = fetch_catalog_verified(str(MARKET), str(TRUST))
    assert type(verified) is dict
    entry, = (item for item in verified["templates"] if item["id"] == ident)
    # Duplicate only existing public signed bytes into an isolated local catalog location.
    alias = offline / "local-mirror"
    alias.mkdir()
    for name in ("catalog.json", "catalog.json.sig"):
        shutil.copyfile(MARKET / name, alias / name)
    package = Path(entry["package_manifest_file"]).parent
    shutil.copytree(MARKET / package, alias / package)
    config = offline / "task.yaml"
    config.write_text(yaml.safe_dump({"project": {"name": "local-provenance"},
                                     "source": {"kind": "file", "local_files": ["owned.json"]},
                                     "plugins": {"catalog_url": str(MARKET), "trust_public_key": str(TRUST)}}),
                      encoding="utf8")
    (offline / "owned.json").write_text("[]", encoding="utf8")
    install = cli("install", ident, "-c", str(config), "--expect-version", entry["version"])
    path = Path(install["installed"]).parent / market_client._INSTALL_META
    receipt = json.loads(path.read_bytes())
    duplicate = market_client.download_template_and_verify(ident, str(alias), offline / "mirror-installed", str(TRUST))
    mirror_meta = duplicate.parent / market_client._INSTALL_META
    mirror = json.loads(mirror_meta.read_bytes())
    assert receipt["catalog_content_sha256"] == mirror["catalog_content_sha256"] == hashlib.sha256(raw).hexdigest()
    assert receipt["market_origin"]["catalog_sha256"] == hashlib.sha256(str(MARKET).encode()).hexdigest()
    assert mirror["market_origin"]["catalog_sha256"] == hashlib.sha256(str(alias).encode()).hexdigest()
    assert receipt["market_origin"]["catalog_sha256"] != mirror["market_origin"]["catalog_sha256"]
    assert mirror["package_manifest_sha256"] == receipt["package_manifest_sha256"] == entry["package_manifest_sha256"]
    assert verify_installed_template(offline / "mirror-installed", ident, str(TRUST))[0]

    # Historical metadata remains accepted and is not backfilled by ordinary verification.
    old = {key: value for key, value in mirror.items() if key != "catalog_content_sha256"}
    mirror_meta.write_text(json.dumps(old), encoding="utf8")
    historical = mirror_meta.read_bytes()
    assert verify_installed_template(offline / "mirror-installed", ident, str(TRUST))[0]
    assert mirror_meta.read_bytes() == historical

    # A catalog change with no matching signature must not create or replace an install receipt.
    (alias / "catalog.json").write_bytes(raw + b"\n")
    with pytest.raises(PermissionError):
        market_client.download_template_and_verify(ident, str(alias), offline / "mirror-installed", str(TRUST))
    assert mirror_meta.read_bytes() == historical


def test_template_install_does_not_trust_content_sha_from_a_catalog_mapping(offline, monkeypatch):
    if not (MARKET / "catalog.json.sig").is_file():
        pytest.skip("requires sibling signed marketplace")
    ident = "geodata/market/local-geojson"
    existing = fetch_catalog_verified(str(MARKET), str(TRUST))
    entry, = (item for item in existing["templates"] if item["id"] == ident)
    # Model a caller with no verified envelope, while preserving real existing payload signature checks.
    entry = {**entry, "catalog_content_sha256": "a" * 64}
    monkeypatch.setattr(market_client, "fetch_catalog_verified", lambda *_args, **_kw: {
        "templates": [entry], "catalog_content_sha256": "b" * 64,
    })
    dest = offline / "unbound-installed"
    template = market_client.download_template_and_verify(ident, str(MARKET), dest, str(TRUST))
    metadata = json.loads((template.parent / market_client._INSTALL_META).read_bytes())
    assert "catalog_content_sha256" not in metadata
    assert metadata["package_manifest_sha256"] == entry["package_manifest_sha256"]
    assert verify_installed_template(dest, ident, str(TRUST))[0]


@pytest.mark.parametrize(
    ("metadata", "expected"),
    [
        ({}, None),
        ({"required_plugins": []}, []),
        (
            {"required_plugins": [{"id": "rows", "version": ">=1.2.0"}, {"id": "other"}]},
            [{"id": "rows", "version": ">=1.2.0"}, {"id": "other"}],
        ),
        ({"required_plugins": [{"id": "rows"}, {"version": ">=1.0.0"}]}, None),
        ({"required_plugins": [{"id": "rows", "version": 2}]}, None),
    ],
)
def test_requirement_display_is_declarative_when_market_is_absent(offline, metadata, expected):
    ident = "fixture/requirements"
    directory = offline / "templates" / ident
    directory.mkdir(parents=True)
    payload = {
        "template": {"id": ident, "name": "requirement test", **metadata},
        "project": {"name": "fixture"},
        "source": {"kind": "rest", "seeds": ["https://example.invalid/"]},
    }
    (directory / "template.yaml").write_text(yaml.safe_dump(payload), encoding="utf-8")
    (listed,) = _listed(ident)
    if expected is None:
        assert "required_plugins" not in listed
    else:
        assert listed["required_plugins"] == expected
