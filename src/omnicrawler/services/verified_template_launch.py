"""Verify and launch one offline built-in file task from an official full template package."""
from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from typing import Any

import yaml

from ..commands.init_project import _create_once
from ..core.config import load_config
from ..core.runtime_paths import application_dir
from ..plugins.catalog_trust import check_revocation
from ..plugins.identity import public_key_bytes_from_pem
from ..plugins.market_client import (
    _TEMPLATE_ID_RE,
    catalog_cache_path,
    catalog_entry_identity,
    fetch_catalog_verified,
    resolve_template_entry,
)
from ..plugins.market_eligibility import require_catalog_compatibility
from ..plugins.package_manifest import MANIFEST_NAME, verify_package
from ..sources.local_files import MAX_LOCAL_BYTES, declared_files
from ..templates.capture import config_digest
from ..templates.launch_receipt import VerifiedLocalTemplateLaunch
from ..templates.template_catalog import TemplateCatalog
from .application_service import ApplicationService
from .template_receiver import render_task
from .template_verification import _read_bounded

_FILE_SCOPE = {
    "project": {"name", "workspace", "template_id", "template_binding"},
    "source": {"kind", "local_files"},
    "crawl": {"max_pages", "concurrency"},
    "extract": {"mode", "item_path", "fields", "enrich"},
    "quality": {"normalize"},
    "outputs": {"jsonl", "csv", "xlsx"},
}


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _require_plain_path(path: Path, root: Path, *, directory: bool) -> None:
    """Check existing project path components without following symlinks or reparse points."""
    if not path.is_relative_to(root) or ".." in path.relative_to(root).parts:
        raise ValueError("已验模板启动的项目路径无效")
    chain = [parent for parent in path.parents if parent.is_relative_to(root)]
    for current in (*reversed(chain), path):
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            continue
        match = stat.S_ISDIR if directory or current != path else stat.S_ISREG
        if not match(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("已验模板启动只接受普通的项目文件和目录")
    if path.resolve() != path:
        raise ValueError("已验模板启动的项目路径无效")


def _require_builtin_file_scope(task: dict[str, Any]) -> None:
    # No additional extensions, network sources, external sinks or runtime permissions in this entry.
    if (task.keys() - _FILE_SCOPE.keys() - {"template_version", "config_version"}
            or any(not isinstance(task.get(key, {}), dict) or task.get(key, {}).keys() - shape
                   for key, shape in _FILE_SCOPE.items())):
        raise ValueError("已验模板启动仅支持原生本地文件任务")
    source, extraction = task.get("source", {}), task.get("extract", {})
    normalizer = task.get("quality", {}).get("normalize", {})
    paths = source.get("local_files")
    if (source.get("kind") != "file" or not isinstance(paths, list) or not paths
            or not all(isinstance(path, str) for path in paths)
            or extraction.get("mode") not in {"json", "html", "csv"}
            or extraction.get("enrich") is not False
            or normalizer not in ({}, {"enabled": False})):
        raise ValueError("已验模板启动仅支持原生本地文件任务")


def run_local_verified_template(
    template_id: str, *, catalog_dir: Path, version: str, parameters: dict[str, Any], target: Path,
) -> dict[str, Any]:
    """One host call. It cannot accept a caller's recipe, installed receipt or purported proof."""
    root = Path.cwd().resolve()
    catalog_dir = catalog_dir.expanduser().resolve()
    requested_target = target.expanduser().absolute()
    target = requested_target.resolve()
    if (root.drive.startswith("\\\\") or not version or not _TEMPLATE_ID_RE.fullmatch(template_id)
            or not catalog_dir.is_dir() or catalog_dir.drive.startswith("\\\\")
            or target != requested_target or target.parent != root
            or target.suffix.lower() not in {".yaml", ".yml"} or target.exists()):
        raise ValueError("请选择本地签名目录、模板确切版本和当前项目中的新 YAML 文件")
    _require_plain_path(requested_target, root, directory=False)
    installed = root / "templates_installed"
    package = installed / template_id
    _require_plain_path(package, root, directory=True)
    if not package.is_dir():
        raise ValueError("未找到当前项目已安装的完整模板包")
    cache_path = catalog_cache_path(installed / ".catalog-cache", str(catalog_dir))
    _require_plain_path(cache_path, root, directory=False)

    # One existing, bundled trust root, captured once: never take a trust key
    # from a selected folder or editable task.
    trust = (application_dir() / "configs" / "plugin_trust.pub.pem").read_text(encoding="utf-8")
    digests: list[str] = []
    catalog = fetch_catalog_verified(
        str(catalog_dir), trust,
        cache_path=cache_path,
        _record_content_sha256=digests.append,
        _unique_cache_temporary=True,
    )
    entry = resolve_template_entry(catalog, template_id)
    allowed, reason = check_revocation(entry, tombstones=catalog.get("tombstones"), plugin_id=template_id)
    if not allowed:
        raise PermissionError(reason)
    require_catalog_compatibility(entry, known=True)
    if len(digests) != 1 or entry.get("version") != version or not entry.get("package_manifest_file"):
        raise ValueError("未能核对签名目录与模板版本")
    verified = verify_package(package, maintainer_public_key=public_key_bytes_from_pem(trust), require_maintainer=True)
    if (verified.package_type, verified.package_id, verified.version, verified.manifest_sha256) != (
        "template", template_id, version, entry.get("package_manifest_sha256"),
    ):
        raise ValueError("已安装模板包与选定目录条目不一致")

    manifest = _read_bounded(package / MANIFEST_NAME)
    template_file = package / "template.yaml"
    template_bytes = _read_bounded(template_file)
    template_sha256 = _sha(template_bytes)
    # Use the exact retained template bytes, not a later file read by the renderer.
    if (_sha(manifest) != verified.manifest_sha256
            or json.loads(manifest)["files"].get("template.yaml") != "sha256:" + template_sha256):
        raise ValueError("已安装模板包在启动前已改变")
    renderer = TemplateCatalog(package)
    record = renderer._read_record(package, template_file, False, yaml_text=template_bytes.decode("utf-8"))
    if record is None or (record.metadata.template_id, record.metadata.version) != (template_id, version):
        raise ValueError("模板内容的标识与选定目录条目不一致")
    task = render_task(renderer, record, parameters, target)
    _require_builtin_file_scope(task)
    # The official package supplies extraction, not task-level extension permission.
    task["project"]["root"] = "."
    task["plugins"] = {"paths": [], "enabled_market_plugins": []}
    yaml_text = yaml.safe_dump(task, allow_unicode=True, sort_keys=False)
    # Do not resolve secret or environment references for this bounded offline path.
    if any(marker in yaml_text for marker in ("${", "secret://")):
        raise ValueError("已验模板本地启动不读取环境或凭据变量")
    config = load_config(target, yaml_text=yaml_text)
    declared_workspace = root / Path(config.section("project").get("workspace", "work/default")).expanduser()
    _require_plain_path(declared_workspace, root, directory=True)
    if config.root != root or config.workspace != declared_workspace or config.workspace == root or config.workspace.exists():
        raise ValueError("已验模板启动需要当前项目中的全新工作区")
    # Refuse invalid/foreign inputs before creating the draft, workspace, or its SQLite DB.
    for path in declared_files(config).values():
        if not path.is_file() or path.stat().st_size > MAX_LOCAL_BYTES:
            raise ValueError("本地导入文件不存在或超过 16 MiB")
    payload = yaml_text.encode("utf-8")
    launch = VerifiedLocalTemplateLaunch(
        template_id, version, digests[0], catalog_entry_identity(entry), verified.manifest_sha256,
        template_sha256, config_digest(config), target, payload, config.root, config.workspace,
    )
    _create_once(target, payload)
    config.workspace.mkdir(parents=True, exist_ok=False)
    return ApplicationService(target)._run_loaded_config(config, _template_launch=launch)
