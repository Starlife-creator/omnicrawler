"""Public package verifier with ephemeral in-memory signers. Never import a fixture plugin."""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import UTC, datetime

import inspect_offer
import pytest

from omnicrawler.plugins.identity import UserIdentity
from omnicrawler.plugins.package_manifest import (
    CREATOR_SIGNATURE_NAME,
    MAINTAINER_SIGNATURE_NAME,
    MANIFEST_NAME,
    sign_creator_package,
    verify_package,
)


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _fixture(tmp_path, monkeypatch, *, edit=None, declaration=None):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    creator = UserIdentity("demo-batch", Ed25519PrivateKey.generate(), datetime.now(UTC))
    maintainer = Ed25519PrivateKey.generate()
    key = maintainer.public_key()
    trust = tmp_path / "host" / "configs" / "plugin_trust.pub.pem"
    trust.parent.mkdir(parents=True)
    trust.write_bytes(key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    monkeypatch.setattr(inspect_offer, "application_dir", lambda: trust.parents[1])
    pkg = tmp_path / "package"
    pkg.mkdir()
    metadata = {"name": "field-alias", "version": "9.9.9", "plugin_types": ["transformer"],
                "execution_mode": "subprocess", "permissions": [], "api_version": 1}
    metadata.update(edit or {})
    # The body intentionally cannot run. A successful inspection proves declarations, never behavior.
    entry = ("PLUGIN_METADATA = " + repr(metadata) + "\n"
             "def handle(operation, payload):\n"
             "    raise AssertionError('do not call this')\n").encode()
    (pkg / "plugin.py").write_bytes(entry)
    (pkg / "plugin.py.sig").write_bytes(maintainer.sign(entry))
    doc = {"protocol": "transformer.transform_many", "version": 1, "operation": "copy_missing_alias",
           "stateless": True, "retry_safe": True, "effects": "none", "plugin_id": "field-alias",
           "plugin_version": "9.9.9", "entry_sha256": _sha(entry), "source": "private_source", "target": "display",
           "rows": 128, "value_bytes": 1024, "request_bytes": 1048576, "response_bytes": 1048576}
    doc.update(declaration or {})
    (pkg / "transform_many.json").write_text(json.dumps(doc), encoding="utf-8")
    signed = sign_creator_package(pkg, package_type="plugin", package_id="field-alias", version="9.9.9",
                                  identity=creator)
    manifest = pkg / MANIFEST_NAME
    (pkg / MAINTAINER_SIGNATURE_NAME).write_bytes(maintainer.sign(manifest.read_bytes()))
    verified = verify_package(pkg, maintainer_public_key=key.public_bytes_raw(), require_maintainer=True)
    assert verified.maintainer_signed and verified.manifest_sha256 == signed.manifest_sha256
    return [str(manifest), signed.manifest_sha256, "private_source", "display"]


def _invoke(tmp_path, capsys, args, *, ok=False):
    def snapshot():
        return {p: (_sha(p.read_bytes()), p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file()}

    before = snapshot()
    code = inspect_offer.main(args)
    captured = capsys.readouterr()
    assert code == (0 if ok else 2) and not captured.err and snapshot() == before
    assert all(name not in captured.out for name in ("private_source", "display", "demo-batch", str(tmp_path)))
    out = json.loads(captured.out)
    assert not out["worker_started"] and not out["execution_authorized"] and not out["implementation_verified"]
    assert out["records_processed"] == 0 and out["preflight_only"]
    if not ok:
        assert out["status"] == "not_verified" and "manifest_sha256" not in out
    return out


def test_pinned_declaration_only(tmp_path, monkeypatch, capsys):
    args = _fixture(tmp_path, monkeypatch)
    verified = _invoke(tmp_path, capsys, args, ok=True)
    assert verified["status"] == "signed_declaration_only" and verified["manifest_sha256"] == args[1]
    assert 786432 < verified["request_bound"] < 1048576
    assert 786432 < verified["response_bound"] < 1048576


@pytest.mark.parametrize("change", [
    {"stateless": False}, {"retry_safe": 1}, {"effects": "state"}, {"entry_sha256": "0"*64},
    {"plugin_version": "9.9.8"}, {"plugin_id": "another"}, {"target": "other"}, {"version": True},
    {"rows": 129}, {"rows": 0}, {"rows": 1.0}, {"value_bytes": 1025}, {"request_bytes": 786432},
    {"response_bytes": 786432}, {"request_bytes": 1048577}, {"response_bytes": -1}, {"unknown": "private_source"},
])
def test_signed_but_out_of_scope(tmp_path, monkeypatch, capsys, change):
    args = _fixture(tmp_path, monkeypatch, declaration=change)
    _invoke(tmp_path, capsys, args)


@pytest.mark.parametrize("change", [
    {"plugin_types": ["transformer", "hook"]}, {"permissions": ["records:write"]}, {"execution_mode": "in_process"},
    {"api_version": True}, {"version": "2.0.0"}, {"secrets": ["placeholder"]}, {"name": "unknown"},
])
def test_entry_and_signature_are_distinct_requirements(tmp_path, monkeypatch, capsys, change):
    args = _fixture(tmp_path, monkeypatch, edit=change)
    _invoke(tmp_path, capsys, args)


@pytest.mark.parametrize("member", [
    "plugin.py", "plugin.py.sig", "transform_many.json", MANIFEST_NAME, CREATOR_SIGNATURE_NAME,
    MAINTAINER_SIGNATURE_NAME, "creator.identity", "extra", "pin", "missing", "trust", "linked", "field",
])
def test_unverified_package(tmp_path, monkeypatch, capsys, member):
    args = _fixture(tmp_path, monkeypatch)
    pkg = tmp_path / "package"
    if member == "pin":
        args[1] = "a"*64
    elif member == "missing":
        (pkg / MAINTAINER_SIGNATURE_NAME).unlink()
    elif member == "trust":
        (tmp_path / "host" / "configs" / "plugin_trust.pub.pem").unlink()
    elif member == "linked":
        try:
            (tmp_path / "linked").hardlink_to(pkg / "plugin.py")
        except PermissionError as exc:
            if sys.platform == "win32" and getattr(exc, "winerror", None) == 5:
                pytest.skip("Windows denied hardlink fixture creation (WinError 5); linked-file check not exercised")
            raise
    elif member == "field":
        args[-1] = args[-2]
    else:
        path = pkg / member
        data = path.read_bytes() if path.exists() else b""
        path.write_bytes(bytes([data[0] ^ 1]) + data[1:] if data else b"!")
    _invoke(tmp_path, capsys, args)


@pytest.mark.parametrize("lower", ["none", "request_bytes", "response_bytes"])
def test_inclusive_wire_bounds(tmp_path, monkeypatch, capsys, lower):
    sent, returned = inspect_offer._frames(128, 1024, "private_source", "display")
    sizes = {"request_bytes": sent, "response_bytes": returned}
    if lower != "none":
        sizes[lower] -= 1
    args = _fixture(tmp_path, monkeypatch, declaration=sizes)
    _invoke(tmp_path, capsys, args, ok=lower == "none")


def test_unbound_offer_is_not_a_grant(tmp_path, monkeypatch, capsys):
    args = _fixture(tmp_path, monkeypatch)
    _invoke(tmp_path, capsys, [*args, "unexpected"])
    _invoke(tmp_path, capsys, [*args[:2], "display", "private_source"])
    _invoke(tmp_path, capsys, args[:2])


def test_recheck_in_same_invocation(tmp_path, monkeypatch, capsys):
    args = _fixture(tmp_path, monkeypatch)
    check = inspect_offer._package

    def change(snapshot, pin):
        version = check(snapshot, pin)
        (tmp_path / "package" / "plugin.py").write_text("# changed", encoding="utf-8")
        return version

    monkeypatch.setattr(inspect_offer, "_package", change)
    assert inspect_offer.main(args) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "not_verified"
