"""Host-version and broker compatibility of a marketplace entry, independent of UI.

This is not a signature decision or an execution grant. Installation still
checks identity, digest and revocation; runtime still checks the actual payload,
Python dependencies, platform components and the default worker.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .._version import __version__
from ..core.market_semver import core_version_satisfies
from ..i18n import _


def catalog_compatibility(
    entry: Mapping[str, Any], current: str = __version__, *,
    tombstones: list[dict[str, Any]] | None = None, item_id: str | None = None,
) -> tuple[str, str]:
    from .catalog_trust import check_revocation
    from .plugin_broker_contracts import validate_required_capabilities

    allowed, reason = check_revocation(dict(entry), tombstones=tombstones, plugin_id=item_id)
    if not allowed:
        return "blocked", reason
    capabilities = entry.get("required_capabilities", {})
    if not isinstance(capabilities, dict):
        return "blocked", _("能力版本声明无效")
    try:
        validate_required_capabilities(capabilities)
    except ValueError as exc:
        return "blocked", _("宿主能力不兼容：") + str(exc)
    if "compatible_core" not in entry:
        # Legacy signed catalogs did not necessarily carry a version range.
        return "unknown", _("兼容性未知")
    constraint = entry["compatible_core"]
    try:
        fits = core_version_satisfies(constraint, current)
    except (TypeError, ValueError):
        return "blocked", _("宿主版本或兼容约束无效：{0}（当前 {1}）").format(constraint, current)
    if not fits:
        return "incompatible", _("不兼容当前版本：需要 OmniCrawler {0}（当前 {1}）").format(constraint, current)
    return "compatible", _("兼容")


def require_catalog_compatibility(entry: Mapping[str, Any], *, known: bool = False) -> None:
    status, detail = catalog_compatibility(entry)
    if status in ("blocked", "incompatible") or known and status == "unknown":
        raise ValueError(detail)


def require_installed_plugin_compatibility(
    root: Path, *, package_id: str, version: str, entry_bytes: bytes, maintainer_key: bytes | None
) -> bool:
    """Recheck a modern installed plugin on this host (e.g. after a downgrade).

    Trust the package manifest under the same maintainer root as the verified
    entry, not a mutable sidecar or an unrelated market listing. Detached legacy
    entries retain their existing signature and entry-metadata admission path.
    True certifies that both signatures covered this exact entry and its YAML.
    """
    import yaml

    from .package_manifest import MANIFEST_NAME, verify_package

    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        return False
    verified = verify_package(root, maintainer_public_key=maintainer_key, require_maintainer=True)
    if (verified.package_type, verified.package_id, verified.version) != ("plugin", package_id, version):
        raise ValueError("已安装插件身份与已签名入口不符")
    raw = manifest_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != verified.manifest_sha256:
        raise ValueError("已安装插件的包清单在复核时发生变化")
    hashes = json.loads(raw)["files"]
    if hashes.get("plugin.py") != "sha256:" + hashlib.sha256(entry_bytes).hexdigest():
        raise ValueError("已安装包清单与本次验证的插件入口不符")
    if "plugin.yaml" not in hashes:
        return False
    data = (root / "plugin.yaml").read_bytes()
    if hashes["plugin.yaml"] != "sha256:" + hashlib.sha256(data).hexdigest():
        raise ValueError("已安装插件的声明在复核时发生变化")
    config = yaml.safe_load(data)
    if not isinstance(config, dict):
        raise ValueError("已安装插件的声明格式无效")
    require_catalog_compatibility(config)
    return True
