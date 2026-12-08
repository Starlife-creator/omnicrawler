"""Narrow host bridge for the signed native PDF entry. No global SDK injection."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.config import load_config
from ..core.runtime_paths import application_dir
from ..services.component_runtime import default_component_manager, leased_ocr_runtime
from .identity import public_key_bytes_from_pem
from .package_manifest import MANIFEST_NAME, verify_package
from .plugin_broker import CapabilityBroker
from .plugin_preflight import _preflight_permissions, _resolve_plugin_permission_grant

_LOG = logging.getLogger(__name__)


def _component_project(entry: Path) -> Path | None:
    return next((p.parent for p in entry.resolve().parents if p.name == "plugins_installed"), None)


def make_ocr_access(
    entry: Path, verified_source: bytes, *, config_path: Path | None = None,
    active_project: Callable[[], Any] | None = None,
) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """Bind version/hash/creator once, and the project's current permission at each use."""
    scoped = config_path is not None
    project = _component_project(entry)
    if config_path is None and project is not None:
        config_path = project / "configs" / "omnicrawler.yaml"
    if config_path is not None and config_path.is_file():
        project = load_config(config_path).root
    key = application_dir() / "configs" / "plugin_trust.pub.pem"
    # A previously trusted creator can still open a PDF. The new broker channel
    # is only for this publisher-signed package with a fresh, explicit project grant.
    package = verify_package(entry.parent, maintainer_public_key=public_key_bytes_from_pem(str(key)),
                             require_maintainer=True)
    raw = (entry.parent / MANIFEST_NAME).read_bytes()
    if (package.package_id != "document-workbench" or package.package_type != "plugin"
            or hashlib.sha256(raw).hexdigest() != package.manifest_sha256
            or json.loads(raw)["files"].get("plugin.py") != "sha256:" + hashlib.sha256(verified_source).hexdigest()):
        raise ValueError("文档组件权限与实际已验签插件不匹配")
    requested = _preflight_permissions(entry, verified_source.decode("utf-8-sig"))

    def check_grant() -> None:
        if (os.environ.get("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "").strip().lower() == "developer"
                or "component:ocr" not in requested):
            raise PermissionError("当前项目未授权此文档工作台使用 component:ocr")
        if config_path is None or not config_path.is_file():
            raise PermissionError("未找到此安装项目的宿主配置，无法确认 component:ocr 授权")
        current = active_project() if active_project is not None else None
        if scoped and (current is None or current.path.resolve() != config_path.resolve()):
            raise PermissionError("当前文档调用不属于授予 OCR 权限的宿主项目")
        if not scoped and ((current.path if current is not None else Path.cwd() / "configs/omnicrawler.yaml").resolve() != config_path.resolve()):
            raise PermissionError("请从明确授权的宿主项目调用组件 OCR")
        settings = load_config(config_path).section("plugins")
        if package.package_id not in (settings.get("enabled_market_plugins") or ()):
            raise PermissionError("当前项目未启用此文档工作台")
        grants = settings.get("permission_grants", {})
        approved = _resolve_plugin_permission_grant(
            plugin_id=package.package_id, version=package.version,
            artifact_sha256=package.manifest_sha256, creator_fingerprint=package.creator.key_fingerprint,
            permission_grants=grants,
        )
        if "component:ocr" not in approved:
            raise PermissionError("请在宿主项目中为此版本的文档工作台明确授权 component:ocr")

    def call(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        name, engine = str(payload.get("component", "")), str(payload.get("engine", ""))
        if operation == "component.ocr.candidates":
            # Hints only: no paths, weights, or execution. A lease + grant are
            # independently required at preflight and at actual recognition.
            rows = default_component_manager().list()
            return {"engines": [{"component": row["name"], "engine": row["runtime"]["engine"]}
                    for row in rows if isinstance(row.get("runtime"), dict)
                    and row["runtime"].get("protocol") == "ocr-file-v1" and row["runtime"].get("engine")]}
        if operation == "component.ocr.describe":
            with leased_ocr_runtime(name, engine=engine,
                                    market_root=(project / "components") if project else None) as runtime:
                check_grant()
                return {"kind": "signed-native", "version": runtime.version,
                        "engine": runtime.engine, "models": "signed-files-verified"}
        if operation != "component.ocr.recognize":
            raise PermissionError("文档工作台桥接仅接受 OCR 操作")
        check_grant()
        # Dispatch only the single declared operation through the normal broker.
        # Its existing validators, signed lease and restricted child environment apply.
        def audit(event: str, detail: dict[str, Any]) -> None:
            _LOG.info("%s plugin=%s operation=%s", event, package.package_id, operation)

        broker = CapabilityBroker(permissions={"component:ocr"}, system_info={}, plugin_id=package.package_id,
                                  audit_hook=audit)
        try:
            return broker.dispatch(operation, payload)
        finally:
            broker.close()

    return call
