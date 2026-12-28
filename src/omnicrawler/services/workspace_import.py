"""Bounded, verified workspace relocation into a fresh directory."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import tempfile
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Collection
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import yaml

from ..core.archive_security import (
    DEFAULT_ZIP_READ_LIMITS,
    copy_zip_member,
    read_zip_member,
    validate_zip_archive,
)
from ..core.config_loader import parse_yaml_mapping
from ..core.models import CrawlRequest
from ..core.utils import atomic_write_text, json_text, utcnow
from ..core.workspace_paths import declared_paths
from ..security.security_audit import scan_config_text
from ..state.migrations import SCHEMA_VERSION
from .workspace_databases import is_owned_state_database


def _relative(value: str, origin: str) -> tuple[str, ...] | None:
    path_type = PureWindowsPath if re.match(r"^[A-Za-z]:[\\/]", origin) or "\\" in origin else PurePosixPath
    try:
        result = path_type(value).relative_to(path_type(origin))
    except ValueError:
        return None
    # Each component must stay a single *relative* component on the destination
    # OS, including POSIX packages imported on Windows.
    if not result.parts or any(part == ".." or "\\" in part or ":" in part for part in result.parts):
        return None
    return result.parts


def _rebind_local_files(
    raw: dict[str, Any], final_workspace: Path, *, origin: str, config_origin: str, package_files: Collection[str],
) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Return an executable URI map only for a fully rebound, explicit local source."""
    source = raw.get("source")
    if not isinstance(source, dict) or not source.get("local_files"):
        return [], {}
    entries = source["local_files"]
    if not isinstance(entries, list) or not config_origin or not origin:
        return [{"config_field": "source.local_files", "reason": "external_or_unknown_origin"}], {}
    if len(entries) > 1000:
        return [{"config_field": "source.local_files", "reason": "invalid_local_files"}], {}
    path_type = PureWindowsPath if PureWindowsPath(origin).drive else PurePosixPath
    original_config = path_type(config_origin)
    if not original_config.is_absolute():
        return [{"config_field": "source.local_files", "reason": "external_or_unknown_origin"}], {}
    base = original_config.parent
    local_root = source.get("local_root")
    if local_root is not None:
        if not isinstance(local_root, str) or not local_root.strip():
            return [{"config_field": "source.local_root", "reason": "invalid_local_root"}], {}
        base = base / local_root
    if not base.is_absolute() or str(base).startswith(("\\\\", "//")) or ".." in base.parts:
        return [{"config_field": "source.local_root", "reason": "external_or_unknown_origin"}], {}
    # Match by source-platform rules, but retain the *archived* spelling when
    # the destination is case-sensitive. ZIP validation already forbids aliases.
    prefix = "project/workspace/"
    packaged = {path_type(name[len(prefix):]): PurePosixPath(name[len(prefix):])
                for name in package_files if name.startswith(prefix)}
    files: list[str] = []
    uri_map: dict[str, str] = {}
    unresolved: list[dict[str, str]] = []
    for index, value in enumerate(entries):
        field = f"source.local_files[{index}]"
        if not isinstance(value, str) or not value:
            unresolved.append({"config_field": field, "reason": "invalid_local_file"})
            continue
        original = base / value
        relative = _relative(str(original), origin)
        if relative is None or _relative(str(original), str(base)) is None:
            unresolved.append({"config_field": field, "reason": "external_or_unknown_origin"})
            continue
        # Authorize from the verified ZIP payload, never by probing the old
        # machine or accepting a coincidentally existing file at the new path.
        member = packaged.get(path_type(*relative))
        if member is None:
            unresolved.append({"config_field": field, "reason": "referenced_file_not_in_package"})
            continue
        files.append(str(Path(*member.parts)))
        target = final_workspace.joinpath(*member.parts).as_uri()
        uri_map[original.as_uri()] = target
        # Local seeds are made from resolved paths, not necessarily the case the
        # user happened to type in a Windows configuration.
        uri_map[path_type(origin).joinpath(*member.parts).as_uri()] = target
    seeds = source.get("seeds")
    if seeds and (not isinstance(seeds, list) or any(not isinstance(x, str) or x not in uri_map for x in seeds)):
        unresolved.append({"config_field": "source.seeds", "reason": "unresolved_local_seed"})
    if unresolved:
        return unresolved, {}
    source["local_root"] = "workspace"
    source["local_files"] = files
    if seeds:
        source["seeds"] = [uri_map[uri] for uri in seeds]
    if str(source.get("kind", "")).lower() != "file":
        return [], {}
    if seeds:
        allowed = set(source["seeds"])
        uri_map = {old: new for old, new in uri_map.items() if new in allowed}
    return [], uri_map


def _rebind_local_frontier(connection: sqlite3.Connection, uri_map: dict[str, str]) -> None:
    """Rekey only native local seeds. No run evidence, statuses or retry budgets change."""
    # Even 'done' can be revisited on a later full cycle. Don't publish live
    # scheduling state with unverified old paths. An ambiguous package stays intact.
    columns = {row[1] for row in connection.execute("PRAGMA table_info(frontier)")}
    required = {"id", "url", "fingerprint", "method", "kind", "render", "headers_json", "body", "depth", "parent_url", "meta_json"}
    if not required.issubset(columns):
        if "url" in columns and not connection.execute("SELECT 1 FROM frontier WHERE url LIKE 'file:%' LIMIT 1").fetchone():
            return
        raise ValueError("无法安全迁移本地请求：旧版队列缺少验证字段，请先在原工作区升级后重新打包")
    rows = connection.execute(
        "SELECT id,url,fingerprint,meta_json,"
        "(method='GET' AND kind='page' AND render=0 AND headers_json='{}' AND body IS NULL AND depth=0 AND parent_url IS NULL) "
        "FROM frontier WHERE url LIKE 'file:%' ORDER BY id"
    )
    for identity, url, fingerprint, metadata, native_shape in rows:
        new_url = uri_map.get(url)
        expected_meta = {"root_url": url, "source_kind": "file", "local_import": True}
        try:
            meta = json.loads(metadata)
        except (ValueError, TypeError):
            meta = None
        if (not new_url or not native_shape or fingerprint != CrawlRequest(url).fingerprint
                or meta != expected_meta or meta["local_import"] is not True):
            raise ValueError(f"无法安全迁移本地请求（frontier #{identity}）：请核对原工作区的本地输入与队列后重新打包")
        new_fingerprint = CrawlRequest(new_url).fingerprint
        if connection.execute("SELECT 1 FROM frontier WHERE fingerprint=? AND id<>?", (new_fingerprint, identity)).fetchone():
            raise ValueError(f"无法安全迁移本地请求（frontier #{identity}）：目标请求身份冲突")
        expected_meta["root_url"] = new_url
        connection.execute(
            "UPDATE frontier SET url=?, fingerprint=?, meta_json=? WHERE id=?",
            (new_url, new_fingerprint, json_text(expected_meta), identity),
        )


def _rebind_database(
    database: Path, stage_root: Path, final_root: Path, origin: str, local_uris: dict[str, str],
) -> list[dict[str, str]]:
    unresolved: list[dict[str, str]] = []
    with closing(sqlite3.connect(database)) as connection, connection:
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("工作区数据库完整性校验失败")
        if connection.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION:
            raise ValueError("工作区数据库版本高于当前程序")
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "frontier" in tables:
            _rebind_local_frontier(connection, local_uris)
        for table, column, hash_column in (
            ("responses", "raw_path", "content_sha256"), ("artifacts", "local_path", "sha256"),
            ("artifact_run_receipts", "local_path", "sha256"),
        ):
            if table not in tables:
                continue
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if not {column, hash_column, "id"}.issubset(columns):
                unresolved.append({"table": table, "reason": "legacy_schema_requires_review"})
                continue
            for identity, value, digest in connection.execute(f"SELECT id,{column},{hash_column} FROM {table}"):
                if not value:
                    continue
                relative = _relative(str(value), origin) if origin else None
                if relative is None and not Path(str(value)).is_absolute() and ".." not in PurePosixPath(str(value)).parts and "\\" not in str(value) and ":" not in str(value):
                    relative = PurePosixPath(str(value)).parts
                if relative is None:
                    unresolved.append({"table": table, "id": str(identity), "reason": "external_or_unknown_origin"})
                    continue
                local = stage_root.joinpath(*relative)
                if local.is_file():
                    with local.open("rb") as stream:
                        actual = hashlib.file_digest(stream, "sha256").hexdigest()
                    if actual != digest:
                        raise ValueError("工作区数据库引用与文件哈希不一致")
                else:
                    unresolved.append({"table": table, "id": str(identity), "reason": "referenced_file_not_in_package"})
                connection.execute(f"UPDATE {table} SET {column}=? WHERE id=?", (str(final_root.joinpath(*relative)), identity))
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("工作区数据库关联校验失败")
    return unresolved


def _rebind_pdf_workbench(workspace: Path, final_workspace: Path, origin: str) -> list[dict[str, str]]:
    """Relocate a packaged PDF workbench project to the imported workspace.

    The PDF project is a nested YAML document, not part of the main task
    config.  Its input/work/output/database paths must not silently keep
    targeting the sender's machine after a workspace migration.
    """
    issues: list[dict[str, str]] = []
    project = workspace / "pdf" / "project.yaml"
    if project.is_file():
        try:
            raw = yaml.safe_load(project.read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            raw = None
            issues.append({"config_field": "pdf.project.yaml", "reason": "invalid_pdf_project_config"})
        if isinstance(raw, dict):
            changed = False
            for field in ("input_dir", "work_dir", "output_dir", "database"):
                value = raw.get(field)
                if not isinstance(value, str) or not value:
                    continue
                if (_relative(value, origin) is None
                        and (PureWindowsPath(value).is_absolute() or PurePosixPath(value).is_absolute())):
                    issues.append({"config_field": f"pdf.project.yaml:{field}", "reason": "external_or_unknown_origin"})
            normalization = raw.get("normalization")
            entity_path = normalization.get("entity_master_csv") if isinstance(normalization, dict) else None
            if isinstance(entity_path, str) and entity_path:
                relative = _relative(entity_path, origin)
                if relative is None and (PureWindowsPath(entity_path).is_absolute() or PurePosixPath(entity_path).is_absolute()):
                    issues.append({"config_field": "pdf.project.yaml:normalization.entity_master_csv",
                                   "reason": "external_or_unknown_origin"})
                elif relative is not None and not workspace.joinpath(*relative).is_file():
                    issues.append({"config_field": "pdf.project.yaml:normalization.entity_master_csv",
                                   "reason": "referenced_file_not_in_package"})

            def _rebase(value: object) -> object:
                nonlocal changed
                if isinstance(value, dict):
                    return {key: _rebase(item) for key, item in value.items()}
                if isinstance(value, list):
                    return [_rebase(item) for item in value]
                if isinstance(value, str):
                    relative = _relative(value, origin)
                    if relative is not None:
                        changed = True
                        return str(final_workspace.joinpath(*relative))
                return value

            raw = _rebase(raw)
            if changed:
                atomic_write_text(project, yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))
    template_base = workspace / "pdf" / "project.yaml.template-base.json"
    if template_base.is_file():
        try:
            payload = json.loads(template_base.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            issues.append({"config_field": "pdf.project.yaml.template-base.json", "reason": "invalid_pdf_project_metadata"})
        else:
            if isinstance(payload, dict) and isinstance(payload.get("path"), str):
                relative = _relative(payload["path"], origin)
                if relative is not None:
                    payload["path"] = str(final_workspace.joinpath(*relative))
                    atomic_write_text(template_base, json.dumps(payload, ensure_ascii=False, indent=2))
                elif PureWindowsPath(payload["path"]).is_absolute() or PurePosixPath(payload["path"]).is_absolute():
                    issues.append({"config_field": "pdf.project.yaml.template-base.json:path", "reason": "external_or_unknown_origin"})
    return issues


def _package_index(
    archive: zipfile.ZipFile,
) -> tuple[dict[str, zipfile.ZipInfo], dict[str, Any], dict[str, str]]:
    """Apply the same archive and manifest bounds before restore or preview."""
    members = validate_zip_archive(
        archive, limits=DEFAULT_ZIP_READ_LIMITS,
        required=("omnicrawler-package.json", "project/config.yaml", "project/workspace.json"),
    )
    if any(members[name].file_size > DEFAULT_ZIP_READ_LIMITS.max_manifest_bytes for name in ("project/config.yaml", "project/workspace.json")):
        raise ValueError("工作区配置或元数据超过大小限制")
    manifest = json.loads(read_zip_member(archive, members["omnicrawler-package.json"], maximum_bytes=DEFAULT_ZIP_READ_LIMITS.max_manifest_bytes))
    if not isinstance(manifest, dict) or manifest.get("format") != 1 or manifest.get("kind") != "full-workspace":
        raise ValueError("仅支持完整工作区包导入")
    hashes = manifest.get("files")
    payloads = {name for name, info in members.items() if not info.is_dir() and name != "omnicrawler-package.json"}
    if not isinstance(hashes, dict) or set(hashes) != payloads:
        raise ValueError("工作区包文件集合与清单不一致")
    if any(not name.startswith("project/workspace/") and name not in {"project/config.yaml", "project/workspace.json"} for name in hashes):
        raise ValueError("工作区包包含未支持的文件位置")
    return members, manifest, hashes


def _relocation_config(
    original: str, manifest: dict[str, Any], hashes: dict[str, str],
    final_workspace: Path, has_member: Callable[[tuple[str, ...]], bool],
) -> tuple[dict[str, Any], str, list[dict[str, str]], dict[str, str]]:
    """Resolve declared paths against the verified payload, never the source machine."""
    if not scan_config_text(original)["ok"]:
        raise ValueError("工作区包配置包含明文凭据，请先改用安全引用")
    raw = yaml.safe_load(original)
    if not isinstance(raw, dict) or not isinstance(raw.get("project", {}), dict):
        raise ValueError("工作区包配置结构无效")
    raw.setdefault("project", {})
    origin = str(manifest.get("workspace_origin") or "")
    if origin and not (PureWindowsPath(origin).is_absolute() or PurePosixPath(origin).is_absolute()):
        raise ValueError("工作区原位置必须是绝对路径")
    unresolved: list[dict[str, str]] = []
    references = declared_paths(raw)
    local_issues, local_uris = _rebind_local_files(
        raw, final_workspace, origin=origin, config_origin=str(manifest.get("config_origin") or ""), package_files=hashes,
    )
    unresolved.extend(local_issues)
    for section_name, field in (("source", "query_file"), ("source", "spider_file"), ("download", "output_dir")):
        section = raw.get(section_name, {})
        value = section.get(field) if isinstance(section, dict) else None
        if isinstance(value, str) and value:
            label = section_name + "." + field
            if not any(node is section and key == field for node, key, _, _ in references):
                references.append((section, field, label, "directory" if field == "output_dir" else "file"))
    for section, reference_key, label, kind in references:
        value = section[reference_key]
        candidate = value
        original_root = str(manifest.get("project_root_origin") or "")
        if original_root and not PureWindowsPath(value).is_absolute() and not PurePosixPath(value).is_absolute():
            path_type = PureWindowsPath if re.match(r"^[A-Za-z]:[\\/]", original_root) else PurePosixPath
            candidate = str(path_type(original_root) / value)
        relative = _relative(candidate, origin) if origin else None
        if relative is not None:
            section[reference_key] = str(Path("workspace").joinpath(*relative))
            if kind == "file" and not has_member(relative):
                unresolved.append({"config_field": label, "reason": "referenced_file_not_in_package"})
        else:
            unresolved.append({"config_field": label, "reason": "external_or_unknown_origin"})
    return raw, origin, unresolved, local_uris


def _preview_destination(destination: Path, minimum: int) -> tuple[str, str]:
    if destination.is_symlink() or destination.exists():
        return "occupied", "not_checked"
    for parent in destination.parents:
        if parent.is_dir():
            try:
                free = shutil.disk_usage(parent).free
            except OSError:
                return "new", "unknown"
            return "new", "minimum_available" if free >= minimum else "insufficient"
        if parent.is_symlink() or parent.exists():
            break
    return "invalid_parent", "not_checked"


def _personal_restore_scope() -> dict[str, str]:
    """Package integrity and relocation do not verify a signer or eligibility to rerun."""
    return {"purpose": "personal_restore_only", "signature": "not_verified", "rerun": "not_verified"}


def _package_platform(manifest: dict[str, Any]) -> str:
    declared = manifest.get("platform")
    if declared is None:
        return "not_checked"
    if (not isinstance(declared, dict)
            or not isinstance(declared.get("system"), str)
            or not isinstance(declared.get("machine"), str)
            or not declared["system"].strip() or not declared["machine"].strip()):
        raise ValueError("工作区包平台元数据无效")
    return "compatible" if declared["system"].strip().lower() == platform.system().lower() else "mismatch"


def _preview_pdf_workbench(archive: zipfile.ZipFile, hashes: dict[str, str], origin: str) -> list[dict[str, str]]:
    """Non-extracting preview of nested PDF workbench references."""
    issues: list[dict[str, str]] = []
    def external(value: object, label: str) -> None:
        if isinstance(value, str) and value and _relative(value, origin) is None and (
                PureWindowsPath(value).is_absolute() or PurePosixPath(value).is_absolute()):
            issues.append({"config_field": f"pdf.project.yaml:{label}", "reason": "external_or_unknown_origin"})
    project_name = "project/workspace/pdf/project.yaml"
    if project_name in hashes:
        if archive.getinfo(project_name).file_size > 2_000_000:
            issues.append({"config_field": "pdf.project.yaml", "reason": "invalid_pdf_project_config"})
        else:
            try:
                raw = yaml.safe_load(archive.read(project_name))
            except (OSError, ValueError, yaml.YAMLError, UnicodeError):
                raw = object()
                issues.append({"config_field": "pdf.project.yaml", "reason": "invalid_pdf_project_config"})
            if isinstance(raw, dict):
                for field in ("input_dir", "work_dir", "output_dir", "database"):
                    external(raw.get(field), field)
                normalization = raw.get("normalization")
                entity = normalization.get("entity_master_csv") if isinstance(normalization, dict) else None
                if isinstance(entity, str) and entity:
                    relative = _relative(entity, origin)
                    if relative is None:
                        external(entity, "normalization.entity_master_csv")
                    elif "project/workspace/" + "/".join(relative) not in hashes:
                        issues.append({"config_field": "pdf.project.yaml:normalization.entity_master_csv",
                                       "reason": "referenced_file_not_in_package"})
    base_name = "project/workspace/pdf/project.yaml.template-base.json"
    if base_name in hashes:
        try:
            payload = json.loads(archive.read(base_name))
        except (OSError, ValueError):
            issues.append({"config_field": "pdf.project.yaml.template-base.json", "reason": "invalid_pdf_project_metadata"})
        else:
            if isinstance(payload, dict):
                external(payload.get("path"), "template-base.json:path")
    return issues

def _verified_preview(archive: zipfile.ZipFile, destination: Path) -> dict[str, Any]:
    members, manifest, hashes = _package_index(archive)
    if (type(manifest["format"]) is not int or not isinstance(manifest.get("exports_included", False), bool)
            or any(not isinstance(manifest.get(key, ""), str)
                   for key in ("workspace_origin", "project_root_origin", "config_origin"))):
        raise ValueError("工作区包元数据无效")
    metadata: dict[str, bytes] = {}
    for name, expected in hashes.items():
        if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise ValueError("工作区包哈希格式无效")
        if name in {"project/config.yaml", "project/workspace.json"}:
            payload = read_zip_member(archive, members[name], maximum_bytes=DEFAULT_ZIP_READ_LIMITS.max_manifest_bytes)
            metadata[name] = payload
            digest = hashlib.sha256(payload).hexdigest()
        else:
            remaining = members[name].file_size
            checksum = hashlib.sha256()
            with archive.open(members[name]) as stream:
                while chunk := stream.read(1024 * 1024):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("工作区包文件超过声明大小")
                    checksum.update(chunk)
            if remaining:
                raise ValueError("工作区包文件大小不一致")
            digest = checksum.hexdigest()
        if digest != expected:
            raise ValueError("工作区包文件哈希校验失败")
    if not isinstance(json.loads(metadata["project/workspace.json"].decode("utf8")), dict):
        raise ValueError("工作区包元数据无效")
    included = {Path(name) for name in hashes}
    original = metadata["project/config.yaml"].decode("utf8")
    raw, origin, issues, _ = _relocation_config(
        original, manifest, hashes, destination / "workspace",
        lambda relative: Path("project", "workspace", *relative) in included,
    )
    issues.extend(_preview_pdf_workbench(archive, hashes, origin))
    # Only after the non-logging YAML parse: reject duplicate task keys without
    # loading the original path, expanding variables or resolving credentials.
    parse_yaml_mapping(Path("config.yaml"), yaml_text=original)
    return {
        "preview_only": True, **_personal_restore_scope(),
        "payload_bytes": sum(members[name].file_size for name in hashes),
        "files": len(hashes), "exports_included": manifest.get("exports_included", False),
        "origin_paths": ("windows" if PureWindowsPath(origin).drive else "posix") if origin else "unknown",
        "identity": "persisted" if raw["project"].get("task_id") else "legacy_unverified",
        "credentials": "original_references_preserved",
        "config_reference_issues": dict(Counter(row["reason"] for row in issues)),
        "database_references": "not_checked", "dependencies": "not_checked", "platform": _package_platform(manifest),
        "review_required": True,
    }


def preview_package(package: Path, destination: Path) -> dict[str, Any]:
    """Read a personal restore package in place. No extraction or project initialization."""
    destination = destination.absolute()
    try:
        with package.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if before.st_size > DEFAULT_ZIP_READ_LIMITS.max_total_bytes:
                raise ValueError("工作区包超过预检大小限制")
            package_sha = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            with zipfile.ZipFile(stream) as archive:
                report = _verified_preview(archive, destination)
            stream.seek(0)
            if (hashlib.file_digest(stream, "sha256").hexdigest() != package_sha
                    or not os.path.samestat(before, package.stat())):
                raise ValueError("工作区包已变化")
        minimum = before.st_size + report["payload_bytes"]
        target, space = _preview_destination(destination, minimum)
    except (OSError, ValueError, TypeError, RuntimeError, EOFError, yaml.YAMLError, zipfile.BadZipFile, zlib.error):
        # Parsing errors may contain member paths or raw YAML. Never echo those in the preview.
        raise ValueError("工作区包预检失败，请核对完整迁移包、配置、大小和文件摘要") from None
    return {**report, "package_sha256": package_sha, "minimum_stage_bytes": minimum,
            "destination": target, "space": space}


def import_package(package: Path, destination: Path, *, expected_sha256: str = "") -> dict[str, Any]:
    """Publish only a completely verified copy, without modifying the source."""
    package, destination = package.resolve(), destination.absolute()
    if destination.exists() or destination.is_symlink():
        raise FileExistsError("工作区导入目标已存在，请选择新目录")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination = destination.parent.resolve() / destination.name
    with tempfile.TemporaryDirectory(prefix=".omnicrawler-import-", dir=destination.parent) as temporary:
        stage = Path(temporary)
        snapshot = stage / "package.zip"
        if shutil.disk_usage(destination.parent).free < package.stat().st_size:
            raise OSError("磁盘空间不足，无法暂存工作区包")
        shutil.copyfile(package, snapshot)
        with snapshot.open("rb") as stream:
            package_sha = hashlib.file_digest(stream, "sha256").hexdigest()
        if expected_sha256 and package_sha != expected_sha256:
            raise ValueError("工作区包已变化，请重新检查")
        project = stage / "project"
        project.mkdir()
        workspace = project / "workspace"
        workspace.mkdir()
        with zipfile.ZipFile(snapshot) as archive:
            members, manifest, hashes = _package_index(archive)
            if _package_platform(manifest) == "mismatch":
                raise ValueError("工作区包平台不匹配，请在相同系统接收或由源端导出平台兼容包")
            workspace_entries = {name.split("/", 3)[2].casefold() for name in hashes
                                 if name.startswith("project/workspace/")}
            needed = sum(members[name].file_size for name in hashes)
            if shutil.disk_usage(destination.parent).free < needed:
                raise OSError("磁盘空间不足，无法导入工作区")
            for name, digest in hashes.items():
                if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                    raise ValueError("工作区包哈希格式无效")
                archive_relative = PurePosixPath(name).relative_to("project")
                target = project.joinpath(*archive_relative.parts)
                if copy_zip_member(archive, members[name], target) != digest:
                    raise ValueError("工作区包文件哈希校验失败")
        config_path = project / "config.yaml"
        original = config_path.read_text(encoding="utf8")
        final_workspace = destination / "workspace"
        raw, origin, unresolved, local_uris = _relocation_config(
            original, manifest, hashes, final_workspace, lambda relative: workspace.joinpath(*relative).is_file(),
        )
        unresolved.extend(_rebind_pdf_workbench(workspace, final_workspace, origin))
        if "state.sqlite3" in workspace_entries:
            database = workspace / "state.sqlite3"
            if database.is_file() and is_owned_state_database(database):
                unresolved.extend(_rebind_database(database, workspace, final_workspace, origin, local_uris))
            else:
                unresolved.append({"database": "state.sqlite3", "reason": "unrecognized_state_database"})
        # Explicit root avoids config discovery changing with its destination.
        raw["project"]["root"] = "."
        raw["project"]["workspace"] = "workspace"
        original_path = project / "config.before-relocation.yaml"
        atomic_write_text(original_path, original)
        atomic_write_text(config_path, yaml.safe_dump(raw, allow_unicode=True, sort_keys=False))
        # Reports are generated metadata, not replacements for archived payloads.
        # The project root cannot contain an archived relocation.json.
        report_path = Path("relocation.json")
        if "relocation.json" not in workspace_entries:
            report_path = Path("workspace") / report_path
        report = {"format": 1, "imported_at": utcnow(), "package_sha256": package_sha,
                  "workspace_origin": origin, "workspace": str(final_workspace), "config": str(destination / "config.yaml"),
                  "identity": "persisted" if raw["project"].get("task_id") else "legacy_unverified",
                  "unresolved_references": unresolved, "exports_included": bool(manifest.get("exports_included", False)),
                  "relocation_report": str(destination / report_path),
                  "credentials": "original_references_preserved"}
        with (project / report_path).open("x", encoding="utf8") as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
        old_manifest = json.loads((project / "workspace.json").read_text(encoding="utf8"))
        if not isinstance(old_manifest, dict):
            raise ValueError("工作区元数据格式无效")
        # Keep the original manifest byte-for-byte if the package includes it.
        # WorkspaceManager.initialize refreshes live metadata as usual.
        if "workspace.json" not in workspace_entries:
            old_manifest.update(config_path=str(destination / "config.yaml"), relocated_from=origin, updated_at=utcnow())
            with (workspace / "workspace.json").open("x", encoding="utf8") as stream:
                json.dump(old_manifest, stream, ensure_ascii=False, indent=2)
        # rename to a fresh sibling is atomic; never use replace on user data.
        if destination.exists() or destination.is_symlink():
            raise FileExistsError("工作区导入目标已存在，请选择新目录")
        project.rename(destination)
        return {"imported": str(destination), **report, **_personal_restore_scope(),
                "review_required": bool(unresolved) or not origin}
