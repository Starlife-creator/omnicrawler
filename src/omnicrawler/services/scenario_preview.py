"""Pure declaration preview. Never install or run a route, load tasks or probe dependencies."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from ..plugins.catalog_trust import check_revocation
from ..plugins.market_eligibility import catalog_compatibility
from .component_recipe import RecipeError, check_compatibility
from .scenario_cards import REQUIRED, validate_card
from .scenario_snapshot import read_snapshot

_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_VERSION = re.compile(r"[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}")
_DIGEST = re.compile("[a-f0-9]{64}")


def _names(values: Any, limit: int = 64) -> set[str]:
    if (not isinstance(values, list) or len(values) > limit
            or not all(isinstance(s, str) and 0 < len(s) <= 128 and s == s.strip() for s in values)
            or len(set(values)) != len(values)):
        raise ValueError
    return set(values)


def _pins(values: Any, *, template: bool = False) -> dict[str, str]:
    if not isinstance(values, list) or len(values) > 16:
        raise ValueError
    result = {}
    for item in values:
        if not isinstance(item, dict) or set(item) != {"id", "version"}:
            raise ValueError
        name, version = item["id"], item["version"]
        if template:
            if not version.startswith("=="):
                raise ValueError
            version = version[2:]
        if not _ID.fullmatch(name) or not _VERSION.fullmatch(version) or name in result:
            raise ValueError
        result[name] = version
    return result


def _index(doc: dict[str, Any], kind: str) -> dict[str, Any] | None:
    if kind not in doc:
        return None
    rows = doc[kind]
    if not isinstance(rows, list) or len(rows) > 4096:
        raise ValueError
    entries = {row["id"]: row for row in rows}
    if len(entries) != len(rows) or not all(isinstance(name, str) and name for name in entries):
        raise ValueError
    return entries


def _component_status(entry: dict[str, Any]) -> str:
    if (type(entry.get("artifact_selection_version")) is not int or entry["artifact_selection_version"] != 1
            or not _DIGEST.fullmatch(entry.get("recipe_digest", "")) or not isinstance(entry.get("artifacts"), list)
            or not entry["artifacts"] or not all(isinstance(artifact, dict) for artifact in entry["artifacts"])
            or not _names(entry.get("platforms", [])) or not _names(entry.get("architectures", []))):
        return "unknown"
    _names(entry.get("python_abi", []))
    try:
        artifacts = check_compatibility(entry)
    except RecipeError:
        return "incompatible"
    if not artifacts or any(not _DIGEST.fullmatch(a.get("sha256", "")) for a in artifacts):
        return "unknown"
    return "compatible"


def _dependency(name: str, version: str, entries: dict[str, Any] | None,
                tombstones: list[dict[str, Any]], *, plugin: bool) -> dict[str, Any]:
    pin = {"id": name, "version": version}
    if not check_revocation(pin, tombstones=tombstones)[0]:
        return {**pin, "status": "incompatible", "reason": "revoked"}
    if entries is None:
        return {**pin, "status": "unknown", "reason": "catalog_section_unavailable"}
    entry = entries.get(name)
    if entry is None:
        return {**pin, "status": "missing", "reason": "not_listed"}
    if not check_revocation(entry, version, tombstones=tombstones)[0]:
        return {**pin, "status": "incompatible", "reason": "revoked"}
    if not entry.get("version"):
        return {**pin, "status": "unknown", "reason": "version_unknown"}
    if entry["version"] != version:
        return {**pin, "status": "missing", "reason": "exact_version_not_listed"}
    if plugin:
        status = catalog_compatibility(entry, tombstones=tombstones)[0]
        if status == "blocked":
            status = "incompatible"
        if status == "compatible" and not _DIGEST.fullmatch(entry.get("package_manifest_sha256", "")):
            status = "unknown"
    else:
        status = _component_status(entry)
    return {**pin, "status": status}


def _preview(catalog: str | Path, package: str | Path) -> dict[str, Any]:
    doc, entry, template, scenario, pins = read_snapshot(catalog, package)
    if (len(entry["id"]) > 160 or not all(_ID.fullmatch(part) for part in entry["id"].split("/"))
            or not _VERSION.fullmatch(entry["version"]) or not _VERSION.fullmatch(template["min_core_version"])):
        raise ValueError
    if (set(scenario) != {"schema_version", "scenario_card", "business_key", "required_columns", "routes"}
            or type(scenario["schema_version"]) is not int or scenario["schema_version"] != 1):
        raise ValueError
    source = scenario["scenario_card"]
    if (type(source.get("schema_version")) is not int or source.get("verification", "unverified") != "unverified"
            or set(source) - {*REQUIRED, "schema_version", "verification", "output_fields"}):
        raise ValueError
    card = validate_card(source)
    key, columns = _names(scenario["business_key"]), _names(scenario["required_columns"])
    routes = scenario["routes"]
    if (not key or not key <= columns <= card["output_fields"].keys()
            or card["host_version"] != entry["compatible_core"] or not isinstance(routes, list)
            or not 1 <= len(routes) <= 8):
        raise ValueError
    tombstones = doc.get("tombstones", [])
    if not isinstance(tombstones, list) or not all(isinstance(t, dict) and t.get("id") for t in tombstones):
        raise ValueError
    host = catalog_compatibility(entry, tombstones=tombstones)[0]
    if host == "blocked":
        raise ValueError
    plugins, components = _index(doc, "plugins"), _index(doc, "components")
    required = _pins(template["required_plugins"], template=True)
    results: list[dict[str, Any]] = []
    for route in routes:
        if (set(route) != {"id", "plugins", "components"} or not _ID.fullmatch(route["id"])
                or any(previous["id"] == route["id"] for previous in results)):
            raise ValueError
        extensions = _pins(route["plugins"])
        if not required.items() <= extensions.items():
            raise ValueError
        ext = [_dependency(k, v, plugins, tombstones, plugin=True) for k, v in extensions.items()]
        deps = [_dependency(k, v, components, tombstones, plugin=False)
                for k, v in _pins(route["components"]).items()]
        statuses = {host, *(d["status"] for d in ext + deps)}
        needs, provides = set(), set()
        for row in ext:
            if row["status"] == "compatible" and plugins is not None:
                needs.update(_names(plugins[row["id"]].get("requires_components", [])))
        for row in deps:
            if row["status"] == "compatible" and components is not None:
                provides.update(_names(components[row["id"]].get("provides", [])))
        if needs - provides:
            statuses.add("unknown")
        result = next(s for s in ("incompatible", "missing", "unknown", "compatible") if s in statuses)
        results.append({"id": route["id"], "status": result, "plugins": ext, "components": deps,
                        "unconfirmed_capabilities": sorted(needs - provides)})
    return {"scope": "signed_snapshot_only", "runtime_available": None, "catalog_sequence": doc["sequence"],
            "verification": card["verification"],
            **pins, "template": {"id": entry["id"], "version": entry["version"], "status": host},
            **{field: card[field] for field in REQUIRED}, "output_fields": card["output_fields"],
            "business_key": scenario["business_key"], "required_columns": scenario["required_columns"],
            "routes": results}


def preview_scenario(catalog: str | Path, package: str | Path) -> dict[str, Any]:
    """Describe one signed method. Invalid snapshots never fall back to unsigned metadata."""
    try:
        return _preview(catalog, package)
    except ImportError:
        raise ValueError("场景预览需要现有的签名验证依赖。") from None
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError, RecursionError, OverflowError,
            yaml.YAMLError):
        raise ValueError("场景预览不可用，请核对本机签名目录、模板包、版本及 scenario.v1.json 声明。") from None
