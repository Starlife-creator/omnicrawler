"""Authenticate a local scenario snapshot with the existing market trust root."""
from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

from .._version import __version__
from ..core import runtime_paths
from ..plugins.catalog_trust import check_catalog_stale, check_revocation, verify_catalog_signature
from ..plugins.identity import public_key_bytes_from_pem
from ..plugins.market_eligibility import catalog_compatibility
from ..plugins.package_manifest import MANIFEST_NAME, PACKAGE_SCHEMA_VERSION, verify_package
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


# The four formally separate acceptance lanes, not a source of fixture truth.
# A listed ID without an authenticated "specialized" declaration stays unknown.
_FORMAL_SPECIALIZED = (
    "environment/market/openmeteo-weather",
    "science/market/arxiv-oai",
    "transport/market/gtfs-static",
    "transport/market/gtfs-stops",
)
_INVENTORY_ID = re.compile(r"[a-z][a-z0-9_-]*(?:/[a-z0-9_-]+)*", re.ASCII)
_INVENTORY_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)*", re.ASCII)
_INVENTORY_SHA256 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_INVENTORY_CREATOR = re.compile(r"[0-9a-f]{32}", re.ASCII)
_FIXED_SAMPLE_MEMBERS = ("sample/fixture.json", "sample/body.txt", "sample/expected.json")


def _is_exact_token(pattern: re.Pattern[str], value: Any, limit: int) -> bool:
    return isinstance(value, str) and len(value) <= limit and pattern.fullmatch(value) is not None


def _accepted_snapshot(catalog: str | Path) -> tuple[Path, str, dict[str, Any], str]:
    """Use only the official bundled public key and baseline sequence/digest."""
    app = runtime_paths.application_dir()
    trust = read_local_input(app / "configs/plugin_trust.pub.pem", 4096).decode("ascii")
    if not trust.startswith("-----BEGIN PUBLIC KEY-----"):
        raise ValueError
    root = _directory(catalog)
    doc, digest = _catalog(root, trust)
    bundled, baseline = _catalog(app / "market", trust)
    if not check_catalog_stale(doc, bundled)[0] or (doc["sequence"] == bundled["sequence"] and digest != baseline):
        raise ValueError
    return root, trust, doc, digest


def _declared_fixture_family(root: Path, entry: dict[str, Any]) -> str:
    """Authenticate only the inventory descriptor via the exact signed catalog digest.

    Do not claim complete package verification, install/load/call, business data
    or an available source: the bodies and expected records are not read here.
    """
    tid, version = entry["id"], entry["version"]
    relative = f"templates/{tid.replace('/', '--')}/versions/{version}"
    pin, creator = entry.get("package_manifest_sha256"), entry.get("creator_fingerprint")
    if (entry.get("package_manifest_file") != f"{relative}/{MANIFEST_NAME}"
            or not _is_exact_token(_INVENTORY_SHA256, pin, 64)
            or not _is_exact_token(_INVENTORY_CREATOR, creator, 32)):
        return "unknown"
    try:
        package = _directory(root / relative)
        raw = read_local_input(package / MANIFEST_NAME, 128 * 1024)
        if hashlib.sha256(raw).hexdigest() != pin:
            return "unknown"
        manifest = load_unique_json(raw.decode("utf-8"))
        if (not isinstance(manifest, dict)
                or type(manifest.get("schema_version")) is not int
                or manifest["schema_version"] != PACKAGE_SCHEMA_VERSION
                or (manifest.get("package_type"), manifest.get("package_id"), manifest.get("version"),
                    manifest.get("creator_fingerprint")) != ("template", tid, version, creator)):
            return "unknown"
        files = manifest.get("files")
        if not isinstance(files, dict) or not all(
            isinstance(files.get(name), str) and files[name].startswith("sha256:")
            and _is_exact_token(_INVENTORY_SHA256, files[name][7:], 64) for name in _FIXED_SAMPLE_MEMBERS
        ):
            return "unknown"
        raw_descriptor = read_local_input(package / _FIXED_SAMPLE_MEMBERS[0], 64 * 1024)
        if files[_FIXED_SAMPLE_MEMBERS[0]] != "sha256:" + hashlib.sha256(raw_descriptor).hexdigest():
            return "unknown"
        descriptor = load_unique_json(raw_descriptor.decode("utf-8"))
        if (not isinstance(descriptor, dict) or not isinstance(descriptor.get("url"), str)
                or not descriptor["url"] or not isinstance(descriptor.get("parameters", {}), dict)):
            return "unknown"
        kind = descriptor.get("verification_kind", "builtin_processor")
        if kind == "specialized":
            return "specialized"
        if kind == "builtin_processor" and descriptor.get("expectation", "positive") == "positive":
            return "standard"
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        pass
    return "unknown"


def template_catalog_inventory(catalog: str | Path) -> dict[str, Any]:
    """Count today's accepted snapshot, not browsable mirrors or an old fixed total."""
    try:
        root, _, doc, digest = _accepted_snapshot(catalog)
        tombstones = doc.get("tombstones", [])
        if not isinstance(tombstones, list) or any(not isinstance(row, dict) for row in tombstones):
            raise ValueError
        entries = doc["templates"]
        seen: set[str] = set()
        rows: list[dict[str, str]] = []
        counts = {"eligible": 0, "revoked": 0, "blocked": 0, "incompatible": 0,
                  "compatibility_unknown": 0, "standard": 0, "specialized": 0, "unclassified": 0}
        named = dict.fromkeys(_FORMAL_SPECIALIZED, "not_listed")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError
            tid, version = entry.get("id"), entry.get("version")
            if (not isinstance(tid, str) or not isinstance(version, str)
                    or not _is_exact_token(_INVENTORY_ID, tid, 160)
                    or not _is_exact_token(_INVENTORY_VERSION, version, 64) or tid in seen):
                raise ValueError
            seen.add(tid)
            row = {"id": tid, "version": version, "classification": "not_applicable"}
            rows.append(row)
            if not check_revocation(entry, version, tombstones=tombstones, plugin_id=tid)[0]:
                status = "revoked"
            else:
                status = catalog_compatibility(entry, tombstones=tombstones, item_id=tid)[0]
            if status != "compatible":
                status = "compatibility_unknown" if status == "unknown" else status
                counts[status] += 1
                row["eligibility"] = status
                if tid in named:
                    named[tid] = status
                continue
            row["eligibility"] = "eligible"
            counts["eligible"] += 1
            family = _declared_fixture_family(root, entry)
            if family == "unknown" or (tid in named and family != "specialized"):
                family = "unclassified"
            row["classification"] = family
            counts[family] += 1
            if tid in named:
                named[tid] = family
        return {
            "scope": "official_signed_catalog_and_fixed_fixture_declarations_only",
            "catalog_sha256": digest, "catalog_sequence": doc["sequence"], "core_version": __version__,
            "listed_templates": len(entries), "counts": counts, "formal_specialized": named,
            "eligible_classification_complete": counts["eligible"] > 0 and counts["unclassified"] == 0,
            "runtime_available": None, "business_acceptance": None,
            "entries": sorted(rows, key=lambda row: row["id"]),
        }
    except (OSError, RuntimeError, ValueError, TypeError, KeyError):
        raise ValueError("无法从单一官方签名快照计算模板目录清单") from None


def read_snapshot(catalog: str | Path, package: str | Path) -> tuple[dict[str, Any], ...]:
    _, trust, doc, digest = _accepted_snapshot(catalog)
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
