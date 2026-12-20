"""Local-only resolution of market-sourced task dependencies.

The runtime path never asks a market for a list, a recommendation, an update or a
fresh revocation feed. It re-verifies what is already installed against the local
trust root, the installed origin receipts and the last saved signed catalogs.
Anything it cannot prove is reported as unknown, never as fresh.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_MODE_BUILTINS = frozenset({"auto", "html", "json", "oai-pmh", "text", "table"})
_ARTICLE = "component-article"


def _trust_source(config: Any, plugins: dict[str, Any]) -> str | None:
    configured = str(plugins.get("trust_public_key") or "").strip()
    if configured:
        path = Path(configured)
        if not path.is_absolute():
            path = config.root / path
        return str(path) if path.is_file() else None
    from ..core.runtime_paths import application_dir

    bundled = application_dir() / "configs" / "plugin_trust.pub.pem"
    return str(bundled) if bundled.is_file() else None


def _plugin_roots(config: Any, plugins: dict[str, Any]) -> list[Path]:
    roots: list[Path] = []
    raw_paths = plugins.get("paths")
    if not isinstance(raw_paths, list):
        return roots
    for raw in raw_paths:
        if not isinstance(raw, str) or not raw.strip():
            continue
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = config.root / candidate
        roots.append(candidate)
    return roots


def _catalog_caches(config: Any, roots: list[Path]) -> list[dict[str, Any]]:
    """Read only already-saved signed catalog snapshots; never fetch a list."""
    catalogs: list[dict[str, Any]] = []
    bases = [config.root / ".omnicrawler" / "catalog-cache"]
    bases += [root / ".catalog-cache" for root in roots]
    bases.append(config.root / "templates_installed" / ".catalog-cache")
    seen: set[Path] = set()
    for base in bases:
        if base in seen or not base.is_dir() or base.is_symlink() or base.is_junction():
            continue
        seen.add(base)
        for path in sorted(base.glob("catalog-*.json")):
            try:
                if path.is_symlink() or path.is_junction():
                    continue
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(payload, dict):
                catalogs.append(payload)
    return catalogs


def _catalog_marker(catalogs: list[dict[str, Any]]) -> dict[str, Any]:
    """Best known saved-catalog identity; absent cache is unknown, not 'fresh'."""
    generated: list[str] = []
    sequences: list[int] = []
    for catalog in catalogs:
        value = catalog.get("generated_at")
        if isinstance(value, str):
            generated.append(value)
        sequence = catalog.get("sequence")
        if type(sequence) is int:
            sequences.append(sequence)
    return {
        "source": "local_cached_catalog" if catalogs else "none",
        "catalog_generated_at": max(generated) if generated else None,
        "catalog_sequence": max(sequences) if sequences else None,
        "fresh": False,
        "detail": "仅使用本机已保存的签名目录缓存，不声称知道离线期间新增的撤销",
    }


def _cached_revocation(catalogs: list[dict[str, Any]], name: str, version: str) -> str:
    from ..plugins.catalog_trust import check_revocation

    for catalog in catalogs:
        tombstones = catalog.get("tombstones")
        # The market generator forbids tombstones and live entries together: a
        # revoked item is removed from plugins/templates/components. Check the
        # top-level tombstones by themselves, never gated on finding an entry.
        if isinstance(tombstones, list) and tombstones:
            try:
                tomb_ok, tomb_reason = check_revocation(
                    {}, version or None, tombstones=tombstones, plugin_id=name
                )
            except (TypeError, ValueError):
                tomb_ok, tomb_reason = True, ""
            if not tomb_ok:
                return str(tomb_reason)
        for key in ("plugins", "templates", "components"):
            entries = catalog.get(key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict) or entry.get("id") != name:
                    continue
                try:
                    allowed, reason = check_revocation(
                        entry, version, tombstones=tombstones, plugin_id=name
                    )
                except (TypeError, ValueError):
                    continue
                if not allowed:
                    return str(reason)
    return ""


def _plugin_version(package_dir: Path) -> str:
    try:
        import yaml

        declared = yaml.safe_load((package_dir / "plugin.yaml").read_text(encoding="utf-8"))
        if isinstance(declared, dict) and declared.get("version"):
            return str(declared["version"])
    except (OSError, ValueError, ImportError):
        pass
    return ""


def _plugin_installed_at(package_dir: Path) -> str | None:
    try:
        metadata = json.loads((package_dir / ".omnicrawler-install.json").read_text(encoding="utf-8"))
        value = metadata.get("installed_at") if isinstance(metadata, dict) else None
        return str(value) if isinstance(value, str) else None
    except (OSError, ValueError):
        return None


def _installed_layout(root: Path, name: str) -> tuple[Path, bool] | None:
    """Return (path, market_layout) for an unlinked installed entry."""
    if not root.is_dir():
        return None
    directory = root / name
    entry = directory / "plugin.py"
    try:
        if (directory.is_dir() and not directory.is_symlink() and not directory.is_junction()
                and entry.is_file() and not entry.is_symlink()):
            return entry, True
    except OSError:
        return None
    single = root / f"{name}.py"
    try:
        if single.is_file() and not single.is_symlink():
            return single, False
    except OSError:
        return None
    return None


def _verify_plugin(
    config: Any,
    root: Path,
    name: str,
    trust: str | None,
    catalogs: list[dict[str, Any]],
    *,
    revocation_check: bool = True,
) -> tuple[str, str, str]:
    """Return (status, detail, revocation_state) for one installed plugin."""
    if trust is None:
        return "unverified", "缺少本机信任根，无法复核已装插件", "unknown_offline"
    from ..plugins.market_client import verify_market_installation

    configured = list(getattr(config, "plugin_catalogs", []) or [])
    default_sources = [str(item.get("url") or "") for item in configured]
    catalog_url = getattr(config, "plugin_catalog_url", "")
    if catalog_url:
        default_sources.append(str(catalog_url))
    bundled = getattr(config, "plugin_bundled_catalog_dir", "")
    if bundled:
        candidate = Path(bundled)
        if not candidate.is_absolute():
            candidate = config.root / candidate
        default_sources.append(str(candidate))
    from ..core.runtime_paths import application_dir

    default_sources.append(str(application_dir() / "market"))
    default_sources.append(str(application_dir().parent / "OmniCrawler-market"))
    try:
        ok, reason = verify_market_installation(
            root,
            name,
            template=False,
            default_trust=trust,
            default_sources=tuple(dict.fromkeys(item for item in default_sources if item)),
            configured_sources=configured,
        )
    except Exception as exc:  # noqa: BLE001 - a failed local check cannot grant a use
        return "unverified", f"本机复核失败：{exc}", "unknown_offline"
    if not ok:
        return "unverified", str(reason), "unknown_offline"
    version = _plugin_version(root / name)
    reason = _cached_revocation(catalogs, name, version) if version and revocation_check else ""
    if reason:
        return "revoked", reason, "revoked"
    return "ready", "本机签名、安装回执与内容摘要复核通过", "clear_known" if catalogs and revocation_check else "unknown_offline"


def _component_dependencies(config: Any) -> list[dict[str, Any]]:
    """Resolve explicitly selected market components (currently the article route)."""
    refs = _task_refs(config)
    article_selected = any(
        name == _ARTICLE and "extract.extractor" in roles for name, roles in refs.items()
    )
    if not article_selected:
        return []
    from .component_market_inventory import local_market_components, matches_catalog
    from .component_market_receipts import list_catalog_installs

    root = config.root / "components"
    try:
        receipts = list_catalog_installs(root)
    except (OSError, ValueError) as exc:
        return [_dep("component", _ARTICLE, "", ["extract.extractor"], True, "unverified",
                     f"组件安装凭据无法读取：{exc}", "unknown_offline", None)]
    entries = [entry for entry in local_market_components() if entry.get("id") == _ARTICLE]
    matching = [r for r in receipts if any(matches_catalog(r, e) for e in entries)] if entries else receipts
    if not matching:
        return [_dep("component", _ARTICLE, "", ["extract.extractor"], True, "missing_required",
                     "未找到与当前签名目录匹配的 extract-article 安装凭据", "unknown_offline", None)]
    receipt = matching[0]
    revoked = receipt.get("revoked") is True
    version = str(receipt.get("version") or "")
    last: str | None = None
    try:
        record = root / ".market-installs" / f"{receipt.get('receipt_id')}.json"
        last = datetime.fromtimestamp(record.stat().st_mtime, UTC).isoformat(timespec="seconds")
    except OSError:
        pass
    if revoked:
        return [_dep("component", _ARTICLE, version, ["extract.extractor"], True, "revoked",
                     str(receipt.get("revocation_reason") or "组件版本已被撤销"), "revoked", last)]
    return [_dep("component", _ARTICLE, version, ["extract.extractor"], True, "ready",
                 "组件安装凭据与共享装配树本机复核通过", "unknown_offline", last)]


def _dep(kind: str, ident: str, version: str, roles: list[str] | set[str], required: bool,
         status: str, detail: str, revocation: str, last_verified: str | None) -> dict[str, Any]:
    return {
        "kind": kind,
        "id": ident,
        "version": version,
        "roles": sorted(roles),
        "required": required,
        "status": status,
        "detail": detail,
        "revocation": revocation,
        "last_verified_at": last_verified,
    }


def _task_refs(config: Any) -> dict[str, set[str]]:
    from ..plugins.plugin_selection import task_references

    return task_references(config)


def _active_roles(config: Any, name: str, roles: set[str]) -> set[str]:
    """Roles that actually consume a plugin for this task (mirrors data_plugin_roles)."""
    active = {role for role in roles if role != "auth.provider"}
    kind = getattr(config, "source_kind", "")
    if kind in {"redis", "scrapy"}:
        active = {role for role in active if role == "transformers"}
    elif kind in {"websocket", "sse", "long_poll"}:
        active = {role for role in active if not role.startswith("extract.")}
    return active


def _role_is_builtin(name: str, role: str, *, overrides_mode: bool) -> bool:
    from ..core.config_defaults import SOURCE_KINDS

    if role == "source.kind":
        return name in SOURCE_KINDS
    if role == "extract.mode":
        return overrides_mode or name in _MODE_BUILTINS
    if role == "extract.extractor":
        return name == _ARTICLE
    if role in {"outputs.exporter", "outputs.plugin_exporters"}:
        return name == "default"
    return False


def resolve_local_dependencies(config: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Build a local resolution for market-sourced task dependencies without network IO."""
    from ..core.export_policy import optional_exporters

    checked = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    plugins = config.section("plugins") if hasattr(config, "section") else {}
    if not isinstance(plugins, dict):
        plugins = {}
    try:
        optional = optional_exporters(config.section("outputs"))
    except (TypeError, ValueError):
        optional = set()
    try:
        refs = _task_refs(config)
    except (OSError, ValueError, TypeError):
        refs = {}
    revocation_enabled = bool(plugins.get("revocation_check", True))
    roots = _plugin_roots(config, plugins)
    catalogs = _catalog_caches(config, roots)
    trust = _trust_source(config, plugins)
    dependencies: list[dict[str, Any]] = []
    overrides_mode = any({"extract.parser", "extract.extractor"} & roles for roles in refs.values())
    fail_open = plugins.get("fail_open") is True
    from .plugin_search_gap import plugin_search_gap as _plugin_search_gap

    proven_gap = bool(_plugin_search_gap(config))
    for name, roles in sorted(refs.items()):
        active = _active_roles(config, name, roles)
        required = False
        relevant = False
        for role in active:
            if _role_is_builtin(name, role, overrides_mode=overrides_mode):
                continue
            relevant = True
            if role == "outputs.plugin_exporters" and (name in optional or fail_open):
                continue
            required = True
        if not relevant:
            continue
        found: tuple[Path, bool, Path] | None = None
        for root in roots:
            layout = _installed_layout(root, name)
            if layout is not None:
                found = (layout[0], layout[1], root)
                break
        if found is None:
            overrides = config.section("source").get("seed_template_overrides")
            extract_uncertain = bool(overrides) and bool(active) and all(
                role.startswith("extract.") for role in active
            )
            if not proven_gap or (required and extract_uncertain):
                keep_status = "unconfirmed"
                keep_detail = "无法在已配置的插件目录证实提供者存在或缺席；未访问市场"
            elif required:
                keep_status, keep_detail = "missing_required", "必需的插件未安装"
            else:
                keep_status, keep_detail = "missing_optional", "可选的附加导出器未安装；主导出不受影响"
            dependencies.append(_dep(
                "plugin", name, "", roles, required, keep_status, keep_detail, "unknown_offline", None,
            ))
            continue
        artifact, market_layout, root = found
        if not market_layout:
            dependencies.append(_dep(
                "plugin", name, "", roles, required, "ready",
                "本地插件（非市场包）；不适用市场来源复核", "unknown_offline", None,
            ))
            continue
        package_dir = artifact.parent
        version = _plugin_version(package_dir)
        last = _plugin_installed_at(package_dir)
        status, detail, revocation = _verify_plugin(
            config, root, name, trust, catalogs, revocation_check=revocation_enabled
        )
        dependencies.append(_dep("plugin", name, version, roles, required, status, detail, revocation, last))
    dependencies.extend(_component_dependencies(config))
    blocking = [
        d for d in dependencies
        if d["required"] and d["status"] in {"missing_required", "unverified", "revoked"}
    ]
    blocking_ids = {d["id"] for d in blocking}
    warnings = [d for d in dependencies if d["status"] != "ready" and d["id"] not in blocking_ids]
    marker = _catalog_marker(catalogs)
    return {
        "schema": 1,
        "checked_at": checked,
        "network_used": False,
        "revocation_check": revocation_enabled,
        "revocation_freshness": marker,
        "dependencies": dependencies,
        "blocking": [d["id"] for d in blocking],
        "warnings": [d["id"] for d in warnings],
        "ok": not blocking,
    }
