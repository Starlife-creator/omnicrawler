"""Inspect a pinned, countersigned alias offer. No import, grant, installation, or dispatch."""
from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from omnicrawler.core.runtime_paths import application_dir
from omnicrawler.plugins.identity import public_key_bytes_from_pem
from omnicrawler.plugins.package_manifest import (
    CREATOR_SIGNATURE_NAME,
    MAINTAINER_SIGNATURE_NAME,
    MANIFEST_NAME,
    verify_package,
)
from omnicrawler.plugins.plugin_preflight import _static_plugin_metadata
from omnicrawler.services.coverage_inputs import _read
from omnicrawler.services.delivery_views import load_unique_json

_OFFER = "transform_many.json"
_ENTRY = "plugin.py"
_LIMITS = {MANIFEST_NAME: 4096, "creator.identity": 2048, _ENTRY: 32768, _OFFER: 2048,
           "plugin.py.sig": 64, CREATOR_SIGNATURE_NAME: 64, MAINTAINER_SIGNATURE_NAME: 64}
_PROFILE = {"protocol": "transformer.transform_many", "version": 1, "operation": "copy_missing_alias",
            "stateless": True, "retry_safe": True, "effects": "none"}


def _require(value):
    if not value:
        raise ValueError("outside offer profile")


def _hash(data):
    return hashlib.sha256(data).hexdigest()


def _snapshot(path, pin):
    # _read validates local-drive spelling and all components before any sibling lookup.
    _require(Path(path).name == MANIFEST_NAME and re.fullmatch("[0-9a-f]{64}", pin))
    raw = _read(path, _LIMITS[MANIFEST_NAME]).encode("utf-8")
    _require(_hash(raw) == pin)
    root = Path(path).absolute().parent
    with os.scandir(root) as items:
        for i, item in enumerate(items):
            _require(i < len(_LIMITS) and item.name in _LIMITS)
    result = {}
    for name, cap in _LIMITS.items():
        member = root / name
        s = member.lstat()
        _require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and 0 < s.st_size <= cap
                 and not getattr(s, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        with member.open("rb") as stream:
            _require(os.path.samestat(os.fstat(stream.fileno()), s))
            result[name] = stream.read(cap + 1)
        _require(len(result[name]) == s.st_size)
        if name.endswith(".sig"):
            _require(len(result[name]) == 64)
    _require(result[MANIFEST_NAME] == raw)
    return result


def _package(snapshot, pin):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key = public_key_bytes_from_pem(str(application_dir() / "configs" / "plugin_trust.pub.pem"))
    # The public verifier works on directories. Give it only the bounded, exact snapshot.
    with TemporaryDirectory() as private:
        directory = Path(private)
        for name, raw in snapshot.items():
            (directory / name).write_bytes(raw)
        verified = verify_package(directory, maintainer_public_key=key, require_maintainer=True)
    _require(verified.maintainer_signed and verified.manifest_sha256 == pin
             and (verified.package_type, verified.package_id) == ("plugin", "field-alias")
             and re.fullmatch(r"[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", verified.version))
    manifest = load_unique_json(snapshot[MANIFEST_NAME])
    _require(type(manifest["schema_version"]) is int and manifest["version"] == verified.version)
    _require(set(manifest["files"]) == {_ENTRY, "creator.identity", _OFFER})
    _require(load_unique_json(snapshot["creator.identity"]) == verified.creator.to_dict())
    _require(key != verified.creator.public_key)
    Ed25519PublicKey.from_public_bytes(key).verify(snapshot["plugin.py.sig"], snapshot[_ENTRY])
    return verified.version


def _entry(raw, version):
    # A literal declaration plus a handle definition, not a guarantee about its implementation.
    _require(raw.startswith(b"PLUGIN_METADATA = "))
    source = raw.decode("utf-8")
    module = ast.parse(source)
    _require(len(module.body) == 2)
    header, handler = module.body
    _require(isinstance(header, ast.Assign) and len(header.targets) == 1 and isinstance(header.targets[0], ast.Name)
             and header.targets[0].id == "PLUGIN_METADATA" and isinstance(header.value, ast.Dict))
    expected = {"name": "field-alias", "version": version, "plugin_types": ["transformer"],
                "execution_mode": "subprocess", "permissions": [], "api_version": 1}
    info = ast.literal_eval(header.value)
    _require(len(header.value.keys) == len(expected) and info == expected and type(info["api_version"]) is int)
    _require(isinstance(handler, ast.FunctionDef) and handler.name == "handle" and not handler.decorator_list
             and not handler.args.posonlyargs and not handler.args.defaults and not handler.args.kwonlyargs
             and not handler.args.vararg and not handler.args.kwarg
             and [a.arg for a in handler.args.args] == ["operation", "payload"])
    meta = _static_plugin_metadata(Path(_ENTRY), source)
    _require(meta is not None and not meta.permissions and not meta.secrets
             and meta.plugin_types == ("transformer",) and meta.execution_mode == "subprocess")


def _frames(count, size, source, target):
    # Prospective wire format only. One escaped NUL costs six bytes for every input byte.
    mark, value = "f" * 64, "\0" * size
    shared = {"run_id": mark, "batch_id": mark, "manifest_sha256": mark, "entry_sha256": mark,
              "source": source, "target": target, "version": 1}
    rows = [{"slot": i, "row_id": mark, "input_sha256": mark} for i in range(1, count + 1)]
    request = {"v": 1, "request_id": mark, "operation": _PROFILE["protocol"],
               "payload": {**shared, "rows": [{**r, "fields": {source: value}} for r in rows]}}
    response = {"request_id": mark, "ok": True,
                "result": {**shared, "rows": [{**r, "action": "set", "fields": {target: value},
                                               "reason": "copy_missing_alias"} for r in rows]}}

    def size_of(frame):
        return len(json.dumps(frame, ensure_ascii=False, allow_nan=False).encode()) + 2

    return size_of(request), size_of(response)


def _inspect(path, pin, source, target):
    _require(source != target and all(re.fullmatch("[a-z][a-z0-9_]{0,31}", x)
                                    and x not in {"plugin_record_key", "pdf_record_key"} for x in (source, target)))
    snapshot = _snapshot(path, pin)
    version = _package(snapshot, pin)
    _entry(snapshot[_ENTRY], version)
    offer = load_unique_json(snapshot[_OFFER].decode("utf-8"))
    identity = {**_PROFILE, "plugin_id": "field-alias", "plugin_version": version,
                "entry_sha256": _hash(snapshot[_ENTRY]), "source": source, "target": target}
    limits = {"rows": 128, "value_bytes": 1024, "request_bytes": 1048576, "response_bytes": 1048576}
    _require(isinstance(offer, dict) and set(offer) == set(identity) | set(limits))
    for name, value in identity.items():
        _require(type(offer[name]) is type(value) and offer[name] == value)
    for name, cap in limits.items():
        _require(type(offer[name]) is int and 1 <= offer[name] <= cap)
    sent, received = _frames(offer["rows"], offer["value_bytes"], source, target)
    _require(sent <= offer["request_bytes"] and received <= offer["response_bytes"])
    _require(_snapshot(path, pin) == snapshot)
    return {"status": "signed_declaration_only", "manifest_sha256": pin, "entry_sha256": identity["entry_sha256"],
            "rows": offer["rows"], "value_bytes": offer["value_bytes"],
            "request_bound": sent, "response_bound": received}


def main(args):
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
    except ImportError:
        output = {"status": "missing_dependency"}
    else:
        try:
            _require(len(args) == 4)
            output = _inspect(*args)
        except (InvalidSignature, UnsupportedAlgorithm, ImportError, ValueError, OSError, KeyError, TypeError, AttributeError,
                SyntaxError, RuntimeError, OverflowError, IndexError):
            output = {"status": "not_verified"}
    print(json.dumps({**output, "preflight_only": True, "execution_authorized": False,
                      "implementation_verified": False, "worker_started": False, "records_processed": 0}))
    return 0 if output["status"] == "signed_declaration_only" else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
