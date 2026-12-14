"""Authenticate a local scenario snapshot with the existing market trust root."""
from __future__ import annotations

import hashlib
import os
import stat
import sys
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

from ..core import runtime_paths
from ..plugins.catalog_trust import check_catalog_stale, verify_catalog_signature
from ..plugins.identity import public_key_bytes_from_pem
from ..plugins.package_manifest import MANIFEST_NAME, verify_package
from .delivery_views import load_unique_json
from .revision_materials import read_local_input

_SCENARIO = "scenario.v1.json"


def _directory(name: str | Path) -> Path:
    value = os.fspath(name)
    if not value.strip() or value.startswith(("//", "\\")) or "://" in value or ".." in PureWindowsPath(value).parts:
        raise ValueError
    path = Path(value).absolute()
    if sys.platform == "win32":
        import ctypes

        if len(path.drive) != 2 or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) not in (2, 3, 6):
            raise ValueError
        if any(os.path.isreserved(part) for part in path.parts[1:]):
            raise ValueError
    for parent in (*reversed(path.parents), path):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError
    return path


def _bound_package(package: Path) -> None:
    # The shared whole-package verifier hashes even assets that the preview never opens.
    limits = {_SCENARIO: 64 * 1024, "template.yaml": 256 * 1024, "creator.identity": 64 * 1024}
    pending = [package]
    count = total = 0
    while pending:
        with os.scandir(pending.pop()) as items:
            for item in items:
                count += 1
                info = item.stat(follow_symlinks=False)
                if count > 128 or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(item.path))
                elif stat.S_ISREG(info.st_mode):
                    total += info.st_size
                    if total > 8 * 1024**2 or info.st_size > limits.get(item.name, 8 * 1024**2):
                        raise ValueError
                else:
                    raise ValueError


def _catalog(root: Path, trust: str) -> tuple[dict[str, Any], str]:
    raw = read_local_input(root / "catalog.json", 4 * 1024**2)
    signature = read_local_input(root / "catalog.json.sig", 64)
    if not verify_catalog_signature(raw, signature, trust):
        raise ValueError
    doc = load_unique_json(raw.decode())
    if (not isinstance(doc, dict) or type(doc.get("schema_version")) is not int or doc["schema_version"] != 1
            or doc.get("trust_model") != "dual-rail-ed25519" or type(doc.get("sequence")) is not int
            or doc["sequence"] < 1 or not isinstance(doc.get("templates"), list)
            or not isinstance(doc.get("plugins"), list)):
        raise ValueError
    return doc, hashlib.sha256(raw).hexdigest()


class _Template(yaml.SafeLoader):
    """Read declarations only. Do not expand settings, secrets, aliases or merges."""

    depth = 0
    count = 0

    def compose_node(self, parent: yaml.Node | None, index: object) -> yaml.Node:
        event = self.peek_event()
        self.count += 1
        self.depth += 1
        if self.depth > 16 or self.count > 4096 or getattr(event, "anchor", None) or getattr(event, "tag", None):
            raise ValueError
        node = super().compose_node(parent, index)
        self.depth -= 1
        return node

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[str, Any]:
        names = [key.value for key, _ in node.value if key.tag == "tag:yaml.org,2002:str"]
        if not len(node.value) == len(names) == len(set(names)):
            raise ValueError
        return super().construct_mapping(node, deep=deep)


def read_snapshot(catalog: str | Path, package: str | Path) -> tuple[dict[str, Any], ...]:
    app = runtime_paths.application_dir()
    trust = read_local_input(app / "configs/plugin_trust.pub.pem", 4096).decode("ascii")
    if not trust.startswith("-----BEGIN PUBLIC KEY-----"):
        raise ValueError
    doc, digest = _catalog(_directory(catalog), trust)
    bundled, baseline = _catalog(app / "market", trust)
    if not check_catalog_stale(doc, bundled)[0] or (doc["sequence"] == bundled["sequence"] and digest != baseline):
        raise ValueError

    root = _directory(package)
    raw = read_local_input(root / MANIFEST_NAME, 128 * 1024)
    pin = hashlib.sha256(raw).hexdigest()
    entry, = [row for row in doc["templates"] if row.get("package_manifest_sha256") == pin]
    _bound_package(root)
    signed = verify_package(root, maintainer_public_key=public_key_bytes_from_pem(trust), require_maintainer=True)
    if (signed.package_type != "template" or signed.manifest_sha256 != pin
            or signed.creator.key_fingerprint != entry.get("creator_fingerprint")
            or (signed.package_id, signed.version) != (entry.get("id"), entry.get("version"))
            or sum(row.get("id") == signed.package_id for row in doc["templates"]) != 1):
        raise ValueError
    # Parse the very bytes matched to the authenticated manifest, not a second path lookup.
    manifest = load_unique_json(raw)
    if type(manifest.get("schema_version")) is not int:
        raise ValueError
    files = manifest["files"]

    def member(name: str, size: int) -> str:
        data = read_local_input(root / name, size)
        if files.get(name) != "sha256:" + hashlib.sha256(data).hexdigest():
            raise ValueError
        return data.decode()

    template = yaml.load(member("template.yaml", 256 * 1024), Loader=_Template)
    scenario = load_unique_json(member(_SCENARIO, 64 * 1024))
    meta = template["template"]
    if (not isinstance(template.get("source"), dict) or not isinstance(template.get("project"), dict)
            or (meta.get("id"), meta.get("version")) != (signed.package_id, signed.version)
            or meta.get("author_fingerprint", signed.creator.key_fingerprint) != signed.creator.key_fingerprint
            or entry.get("compatible_core") != ">=" + meta["min_core_version"]
            or meta.get("compatible_core", entry["compatible_core"]) != entry["compatible_core"]):
        raise ValueError
    if any("scenario_card" in source and source["scenario_card"] != scenario["scenario_card"]
           for source in (entry, meta)):
        raise ValueError
    fields = template["extract"]["fields"]
    if not isinstance(fields, dict) or any(column not in fields for column in scenario["required_columns"]):
        raise ValueError
    return doc, entry, meta, scenario, {"catalog_sha256": digest, "package_manifest_sha256": pin}
