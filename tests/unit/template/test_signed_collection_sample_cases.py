"""A signed empty collection case supplements, never replaces, a positive preview."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from omnicrawler.plugins.identity import UserIdentity
from omnicrawler.plugins.package_manifest import (
    MAINTAINER_SIGNATURE_NAME,
    MANIFEST_NAME,
    sign_creator_package,
)
from omnicrawler.services.market_template_trial import preview_sample


def signed(
    tmp_path, *, body, contract=True, positive=None, kind="builtin_processor", marker="confirmed_empty"
):
    root = tmp_path / "installed"
    base = root / "sample"
    extra = base / "cases/confirmed_empty"
    extra.mkdir(parents=True)
    url = "https://preview.invalid/items"
    template = {
        "template": {"id": "test/collections", "name": "Collections", "version": "1.0.0"},
        "project": {"name": "test", "workspace": "w"},
        "source": {"kind": "rest", "seeds": [url]},
        "extract": {"mode": "json", "item_path": "$.items[*]", "fields": {"id": {"path": "id"}}},
    }
    if contract:
        template["extract"]["processor_options"] = {"collection_contract": {"object_array": True}}
    (root / "template.yaml").write_text(yaml.safe_dump(template), encoding="utf8")

    def save(p, obj):
        p.write_text(json.dumps(obj), encoding="utf8")

    save(base / "fixture.json", {"url": url, "verification_kind": kind, "confirmed_empty_case": True})
    save(base / "body.txt", {"items": [{"id": 7}]} if positive is None else {"items": positive})
    save(base / "expected.json", [{"id": 7}] if positive is None else positive)
    save(extra / "fixture.json", {"url": url, "expectation": marker})
    save(extra / "body.txt", body)
    save(extra / "expected.json", [])
    # These identities are intentionally ephemeral and only sign pytest temp files.
    creator = UserIdentity("synthetic", Ed25519PrivateKey.generate(), datetime.now(UTC))
    publisher = Ed25519PrivateKey.generate()
    verified = sign_creator_package(
        root, package_type="template", package_id="test/collections", version="1.0.0", identity=creator
    )
    (root / MAINTAINER_SIGNATURE_NAME).write_bytes(publisher.sign((root / MANIFEST_NAME).read_bytes()))
    pem = (
        publisher.public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )
    return (
        root,
        dict(
            id="test/collections",
            version="1.0.0",
            compatible_core=">=0.7.0",
            package_manifest_sha256=verified.manifest_sha256,
        ),
        pem,
    )


def test_secondary_requires_positive_and_affirmative_collection(tmp_path, monkeypatch):
    history = tmp_path / "checks.sqlite"
    monkeypatch.setenv("OMNICRAWL_TEMPLATE_CHECKS_PATH", str(history))
    args = signed(tmp_path, body={"items": []})
    _, _, report = preview_sample(*args)
    assert report["ok"] and report["actual_records"] == 1
    assert report["confirmed_empty_case"]["ok"] and report["confirmed_empty_case"]["actual_records"] == 0
    assert '"id": 7' in report["preview"] and not report["network_accessed"] and not history.exists()
    (args[0] / "sample/cases/confirmed_empty/body.txt").write_text("{}", encoding="utf8")
    with pytest.raises(ValueError):
        preview_sample(*args)


@pytest.mark.parametrize(
    "body,contract",
    [
        ({"error": "unavailable"}, True),
        ({"items": {}}, True),
        ({"items": []}, False),
        ({"items": [{"id": 9}]}, True),
    ],
)
def test_error_unmarked_zero_or_nonempty_is_not_certified(tmp_path, body, contract):
    _, _, report = preview_sample(*signed(tmp_path, body=body, contract=contract))
    assert not report["ok"] and not report["confirmed_empty_case"]["ok"]
    assert report["verification"] == "unverified" and "preview" not in report


def test_empty_cannot_substitute_for_positive(tmp_path):
    with pytest.raises(ValueError, match="真值"):
        preview_sample(*signed(tmp_path, body={"items": []}, positive=[]))


def test_non_native_or_missing_markers_fail_closed(tmp_path):
    with pytest.raises(ValueError, match="专项验收"):
        preview_sample(*signed(tmp_path / "non-native", body={}, kind="specialized"))
    with pytest.raises(ValueError, match="缺少"):
        preview_sample(*signed(tmp_path / "no-marker", body={"items": []}, marker="unknown"))
