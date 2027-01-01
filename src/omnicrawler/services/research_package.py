from __future__ import annotations

import hashlib
import json
import platform
import re
import shutil
import sqlite3
import tempfile
import uuid
import zipfile
import zlib
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from .._version import __version__
from ..core.archive_security import (
    DEFAULT_ZIP_READ_LIMITS,
    UnsafePackageError,
    copy_zip_member,
    read_zip_member,
    validate_zip_archive,
)
from ..core.config import AppConfig
from .atomic_output import atomic_output

MANIFEST_NAME = "omnicrawler-package.json"
# P9-A1（B08-007）：扩展非标准连接串键名——研究包默认即分享，凭据可能藏在
# jdbc:/dsn/db_url 等键下而键名不含传统敏感词。注意不放 "url"/"uri" 这类宽泛键：
# 正常网页 URL 字段太多，应保留信息，仅由值级 redact_url 隐藏内嵌凭据。
_SENSITIVE = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "proxy",
    "api_key",
    "api-key",
    "access_key",
    # ★ 2026-12-03：同上一个道理 —— 下划线写法命中不了连字符形式。
    #   实测：`{"access-key": "sk-3"}` 在研究包里**原样存留**。
    "access-key",    "client_secret",
    "conn",
    "connection",
    "dsn",
    "db_url",
    "database_url",
    "jdbc",
    "endpoint",
)


# B08-007：值内嵌 URL 凭据也须脱敏——研究包默认即分享，
# 凭据可能藏在 jdbc:/http 连接串里而键名不含敏感词。P9-A1 起统一用共享工具。
#
# ★★ 2026-12-03（实测）：用 `redact_url` 只能挡 `user:pass@host`，
#   **查询参数里的凭据原样写进研究包**（研究包是默认要分享出去的）：
#
#       source.seeds[0] = "https://example.com/x?api_key=tok_RP_LEAK"
#       config.redacted.yaml -> …?api_key=tok_RP_LEAK   ← 漏
#
#   换成严格的那个。
from ..security.redaction import redact_log_text as _redact_url

_SHARE_TEXT_SUFFIXES = {".csv", ".json", ".jsonl", ".txt", ".md", ".log", ".html", ".xml", ".yaml", ".yml"}


def _scrub_path_text(value: str, replacements: list[tuple[str, str]]) -> str:
    for old, new in replacements:
        value = value.replace(old, new)
    return value


def _scrub_path_bytes(payload: bytes, replacements: list[tuple[str, str]]) -> bytes:
    for old, new in replacements:
        payload = payload.replace(old.encode("utf-8"), new.encode("utf-8"))
    return payload


def _scrub_value(value: Any, replacements: list[tuple[str, str]]) -> Any:
    if isinstance(value, dict):
        return {str(key): _scrub_value(item, replacements) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_value(item, replacements) for item in value]
    if isinstance(value, str):
        return _scrub_path_text(value, replacements)
    return value


def _scrub_sqlite_paths(database: Path, replacements: list[tuple[str, str]]) -> None:
    """Replace sender absolute paths in text columns of the share copy only."""
    connection = sqlite3.connect(database)
    try:
        tables = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'") if isinstance(row[0], str)]
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            columns = connection.execute(f"PRAGMA table_info({quoted})").fetchall()
            for column in columns:
                name = column[1]
                if not isinstance(name, str):
                    continue
                column_sql = '"' + name.replace('"', '""') + '"'
                for old, new in replacements:
                    try:
                        connection.execute(f"UPDATE {quoted} SET {column_sql} = replace({column_sql}, ?, ?) "
                                           f"WHERE typeof({column_sql}) = 'text'", (old, new))
                    except sqlite3.OperationalError:
                        # Internal/virtual tables can be read-only; the public share DB has none.
                        continue
        connection.commit()
        connection.execute("VACUUM")
    finally:
        connection.close()


def _sender_replacements(config: AppConfig) -> list[tuple[str, str]]:
    candidates = [
        (str(config.path), "<sender-config>"),
        (str(config.root), "<sender-root>"),
        (str(config.workspace), "<sender-workspace>"),
    ]
    normalized: list[tuple[str, str]] = []
    for old, new in sorted(candidates, key=lambda item: len(item[0]), reverse=True):
        if old and old not in {existing for existing, _ in normalized}:
            normalized.append((old, new))
            forward = old.replace("\\", "/")
            if forward != old:
                normalized.append((forward, new))
            escaped = old.replace("\\", "\\\\")
            if escaped != old:
                normalized.append((escaped, new))
    return normalized


def _restore_new_identity(payload: bytes, *, new_task_id: str | None = None) -> bytes:
    document = yaml.safe_load(payload) or {}
    if not isinstance(document, dict):
        raise ValueError("Invalid research package config")
    project = document.get("project")
    project = project if isinstance(project, dict) else {}
    project["task_id"] = new_task_id or uuid.uuid4().hex
    document["project"] = project
    document.pop("plugin_paths", None)
    plugins = document.setdefault("plugins", {})
    if isinstance(plugins, dict):
        plugins["permission_grants"] = {}
        plugins["enabled_market_plugins"] = []
        plugins["paths"] = []
        plugins.pop("approved_permissions", None)
    return yaml.safe_dump(document, allow_unicode=True, sort_keys=False).encode("utf-8")


def _redact(value: Any, key: str = "") -> Any:
    normalized_key = key.casefold().replace(" ", "_")
    if any(marker in normalized_key for marker in _SENSITIVE) and value not in (None, "", [], {}):
        return "<redacted; restore through secret:// or environment variable>"
    if isinstance(value, dict):
        return {str(name): _redact(item, str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _redact_url(value)
    return value


def _sqlite_snapshot(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(source)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


class _ScrubbedOutput:
    def __init__(self, path: Path, replacements: list[tuple[str, str]]) -> None:
        self.path = path
        self.replacements = replacements


def _write_member(archive: zipfile.ZipFile, name: str, value: bytes | Path | _ScrubbedOutput) -> str:
    """Hash the bytes written, not an earlier reading of a mutable output."""
    if isinstance(value, _ScrubbedOutput):
        payload = _scrub_path_bytes(value.path.read_bytes(), value.replacements)
        archive.writestr(name, payload)
        return hashlib.sha256(payload).hexdigest()
    if isinstance(value, bytes):
        archive.writestr(name, value)
        return hashlib.sha256(value).hexdigest()
    digest = hashlib.sha256()
    with value.open("rb") as source, archive.open(name, "w") as member:
        while block := source.read(1024 * 1024):
            member.write(block)
            digest.update(block)
    return digest.hexdigest()


def create_research_package(
    config: AppConfig,
    target: Path,
    *,
    include_raw: bool = False,
    include_artifacts: bool = False,
) -> dict[str, Any]:
    """Create a checksum-verified, secret-redacted package for research reproduction."""

    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    entries: dict[str, bytes | Path | _ScrubbedOutput] = {}
    replacements = _sender_replacements(config)
    try:
        source_config = yaml.safe_load(config.path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        source_config = config.raw
    # A research handoff is shared by default: no sender absolute paths or
    # plugin grants travel with it. Backup (include_artifacts=True) keeps the
    # complete restore state and the original paths remain restorable.
    if not include_artifacts:
        source_config = _scrub_value(source_config, replacements)
    safe_config = _redact(source_config)
    if not include_artifacts and isinstance(safe_config, dict):
        safe_config.pop("plugin_paths", None)
        safe_config.setdefault("plugins", {})
    if not include_artifacts and isinstance(safe_config.get("plugins"), dict):
        plugins = safe_config["plugins"]
        # A receiver chooses their own plugin search paths, including external ones.
        plugins["paths"] = []
        if "permission_grants" in plugins:
            plugins["permission_grants"] = {}
        if plugins.get("enabled_market_plugins"):
            plugins["enabled_market_plugins"] = []
        plugins.pop("approved_permissions", None)
    if not isinstance(safe_config, dict) or not isinstance(safe_config.get("project", {}), dict):
        raise ValueError("研究包源配置及 project 段必须为映射")
    # The archive always puts the SQLite snapshot and output next to this config.
    # Pin root as well as workspace so an unrelated ancestor pyproject cannot take precedence.
    restored_config = {**safe_config, "project": {**safe_config.get("project", {}), "root": ".", "workspace": "."}}
    for name, definition in [
        ("config.redacted.yaml", restored_config), ("config.source.redacted.yaml", safe_config),
    ]:
        entries[f"project/{name}"] = yaml.safe_dump(definition, allow_unicode=True, sort_keys=False).encode("utf-8")
    environment = {
        "omnicrawler_version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
            "created_at": datetime.now(UTC).isoformat(),
    }
    entries["project/environment.json"] = json.dumps(
        environment, ensure_ascii=False, indent=2
    ).encode("utf-8")
    output = config.workspace / "output"
    if output.is_dir():
        for path in sorted(output.rglob("*")):
            if path.is_file():
                name = f"project/output/{path.relative_to(output).as_posix()}"
                if not include_artifacts and path.suffix.lower() in _SHARE_TEXT_SUFFIXES:
                    # Keep the producer-late read: a concurrent delivery update is
                    # the bytes this package actually scrubs and hashes on write.
                    entries[name] = _ScrubbedOutput(path, replacements)
                else:
                    entries[name] = path
    for path in sorted((config.root / "plugins").rglob("*")) if (config.root / "plugins").is_dir() else []:
        if path.is_file() and "__pycache__" not in path.parts:
            entries[f"project/plugins/{path.relative_to(config.root / 'plugins').as_posix()}"] = path
    for folder, enabled in (("raw", include_raw), ("artifacts", include_artifacts)):
        source = config.workspace / folder
        if enabled and source.is_dir():
            for path in sorted(source.rglob("*")):
                if path.is_file():
                    entries[f"project/{folder}/{path.relative_to(source).as_posix()}"] = path

    # Inventory is fixed before staging so the temporary sibling is never included.
    with atomic_output(target, {}) as staged, tempfile.TemporaryDirectory(prefix="omnicrawler-package-") as temporary:
        snapshot = Path(temporary) / "state.sqlite3"
        state_path = config.workspace / "state.sqlite3"
        if state_path.is_file():
            _sqlite_snapshot(state_path, snapshot)
            if not include_artifacts:
                _scrub_sqlite_paths(snapshot, replacements)
            entries["project/state.sqlite3"] = snapshot
        readme = (
            b"OmniCrawler research reproduction package\n\n"
            b"Use an installed OmniCrawler from the restored directory.\n"
            b"The manifest contains SHA-256 hashes for integrity verification.\n"
            b"Inspect the restored workspace:\n  omnicrawler status -c project/config.redacted.yaml\n"
            b"config.redacted.yaml uses the packaged project/ directory as its root and workspace.\n"
            b"project/config.source.redacted.yaml preserves the redacted source settings for reference only.\n"
            b"Before any new run, review paths, original inputs, optional plugins and required credentials.\n"
            b"Inputs and machine-specific resources are not automatically relocated.\n"
        )
        entries["README.txt"] = readme + (
            b"After that review, work on a copy if you intend to resume:\n  "
            b"omnicrawler resume -c project/config.redacted.yaml\n"
            if snapshot.is_file() else b"No state database was included; there is no archived run to resume.\n"
        )
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            hashes = {
                name: _write_member(archive, name, value)
                for name, value in entries.items()
                if not isinstance(value, Path) or value.resolve() != target
            }
            manifest = {
                "format": 1,
                "kind": "research-reproduction",
                "created_at": environment["created_at"],
                "include_raw": include_raw,
                "include_artifacts": include_artifacts,
                "platform": {"system": platform.system(), "machine": platform.machine()},
                "files": hashes,
            }
            archive.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))
        package_digest = _sha256(staged)
    return {"created": str(target), "files": len(hashes), "sha256": package_digest}


def create_backup(config: AppConfig, target: Path, *, include_raw: bool = False) -> dict[str, Any]:
    return create_research_package(
        config,
        target,
        include_raw=include_raw,
        include_artifacts=True,
    )


class ShareRestoreCancelledError(RuntimeError):
    """The receiver cancelled before the restored copy was published."""


def _manifest_and_members(archive: zipfile.ZipFile) -> tuple[dict[str, zipfile.ZipInfo], dict[str, Any], dict[str, str]]:
    members = validate_zip_archive(archive, required=(MANIFEST_NAME, "project/config.redacted.yaml"),
                                   limits=DEFAULT_ZIP_READ_LIMITS)
    manifest = json.loads(read_zip_member(archive, members[MANIFEST_NAME],
                                          maximum_bytes=DEFAULT_ZIP_READ_LIMITS.max_manifest_bytes))
    if not isinstance(manifest, dict) or manifest.get("format") != 1 or manifest.get("kind") != "research-reproduction":
        raise ValueError("仅支持研究复现分享结果包")
    files = manifest.get("files")
    payloads = {name for name, info in members.items() if not info.is_dir() and name != MANIFEST_NAME}
    if not isinstance(files, dict):
        raise ValueError("分享结果包缺少文件清单")
    missing = sorted(set(files) - payloads)
    if missing:
        raise UnsafePackageError("分享结果包缺少必需成员: " + ", ".join(missing[:5]))
    if payloads - set(files):
        raise ValueError("分享结果包含未登记成员")
    for name, digest in files.items():
        pure = PurePosixPath(name)
        if (not name or pure.is_absolute() or ".." in pure.parts or "\\" in name or ":" in name
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise ValueError("分享结果包成员路径或摘要无效")
    return members, manifest, files


def _member_digest(archive: zipfile.ZipFile, info: zipfile.ZipInfo, cancel: Callable[[], bool] | None = None) -> str:
    digest = hashlib.sha256()
    size = 0
    with archive.open(info) as stream:
        while block := stream.read(1024 * 1024):
            if cancel is not None and cancel():
                raise ShareRestoreCancelledError("分享结果包恢复已取消，未创建目标")
            size += len(block)
            if size > info.file_size:
                raise UnsafePackageError("分享结果包成员大小超出清单")
            digest.update(block)
    if size != info.file_size:
        raise UnsafePackageError("分享结果包成员大小与清单不符")
    return digest.hexdigest()


def _share_platform(manifest: dict[str, Any], environment: dict[str, Any]) -> str:
    declared = manifest.get("platform")
    if declared is None:
        value = environment.get("platform")
        if not isinstance(value, str) or not value:
            return "not_checked"
        lower = value.casefold()
        system = ("Windows" if lower.startswith("windows") else "Linux" if lower.startswith("linux")
                  else "Darwin" if "mac" in lower or lower.startswith("darwin") else "")
        if not system:
            return "unknown"
    elif isinstance(declared, dict) and isinstance(declared.get("system"), str) and declared["system"].strip():
        system = declared["system"].strip()
    else:
        return "unknown"
    return "compatible" if system.casefold() == platform.system().casefold() else "mismatch"


def _target_space(target: Path, minimum: int) -> str:
    for parent in target.parents:
        if parent.is_dir():
            try:
                free = shutil.disk_usage(parent).free
            except OSError:
                return "unknown"
            return "sufficient" if free >= minimum else "insufficient"
        if parent.exists() or parent.is_symlink():
            break
    return "unknown"


def preview_research_package(package: Path, target: Path, *, expected_sha256: str = "",
                             new_identity: bool = False, cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Read-only verification bound to the original package bytes, mode and receiver target."""
    package, target = package.resolve(), target.expanduser().resolve()
    if not package.is_file():
        raise FileNotFoundError("找不到分享结果包")
    try:
        package_sha = _sha256(package)
        if expected_sha256 and package_sha != expected_sha256:
            raise ValueError("分享结果包已变化，请重新检查")
        with zipfile.ZipFile(package) as archive:
            members, manifest, files = _manifest_and_members(archive)
            for name in sorted(files):
                if _member_digest(archive, members[name], cancel) != files[name]:
                    raise ValueError("分享结果包文件摘要校验失败")
            environment_raw = read_zip_member(archive, members["project/environment.json"], maximum_bytes=1024 * 1024) \
                if "project/environment.json" in members else b"{}"
            environment = json.loads(environment_raw)
            if not isinstance(environment, dict):
                raise ValueError("分享结果包环境信息无效")
            config_raw = read_zip_member(archive, members["project/config.redacted.yaml"], maximum_bytes=1024 * 1024)
            loaded = yaml.safe_load(config_raw) or {}
            if not isinstance(loaded, dict) or not isinstance(loaded.get("project"), dict):
                raise ValueError("分享结果包配置结构无效")
            config: dict[str, Any] = loaded
    except ShareRestoreCancelledError:
        raise
    except UnsafePackageError:
        raise
    except ValueError:
        raise
    except (OSError, zipfile.BadZipFile, zlib.error, yaml.YAMLError, json.JSONDecodeError, RecursionError):
        raise ValueError("分享结果包预检失败，请核对原包字节与文件摘要") from None
    raw_plugins = config.get("plugins")
    plugins: dict[str, Any] = raw_plugins if isinstance(raw_plugins, dict) else {}
    occupancy = "occupied" if target.exists() or target.is_symlink() else "new"
    payload_bytes = sum(members[name].file_size for name in files)
    mode = "backup" if manifest.get("include_artifacts") else "shared_result"
    output_files = [name for name in files if name.startswith("project/output/")]
    return {"format": 1, "kind": "research-reproduction", "preview_only": True,
            "mode": mode, "identity": "new" if new_identity else "preserved",
            "package_sha256": package_sha, "package_bytes": package.stat().st_size,
            "files": len(files), "payload_bytes": payload_bytes, "project": str(config["project"].get("name", "")),
            "source_kind": str((config.get("source") or {}).get("kind", "") if isinstance(config.get("source"), dict) else ""),
            "state_included": "project/state.sqlite3" in files, "output_files": len(output_files),
            "outputs_included": bool(output_files), "environment": {key: str(environment.get(key, "")) for key in
            ("omnicrawler_version", "python", "platform", "created_at")},
            "platform": _share_platform(manifest, environment), "target": str(target), "target_state": occupancy,
            "space": _target_space(target, payload_bytes) if occupancy == "new" else "not_checked",
            "redaction": {"plugins_paths_empty": not bool(plugins.get("paths")),
                           "permission_grants_empty": not bool(plugins.get("permission_grants")),
                           "market_plugins_disabled": not bool(plugins.get("enabled_market_plugins"))},
            "scope": {"purpose": "shared_result_restore", "execution": "not_started", "reauthorization_required": True}}


def _rekey_restored_identity(database: Path, old_task_id: str, old_project: str, new_task_id: str,
                             config_path: str) -> None:
    keys = {f"id:{old_task_id}"} if old_task_id else set()
    if old_project:
        keys.add(f"legacy:{old_project}")
    with closing(sqlite3.connect(database)) as connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if keys and "run_identities" in tables:
            marks = ",".join("?" for _ in keys)
            connection.execute(f"UPDATE run_identities SET task_key=? WHERE task_key IN ({marks})",
                               (f"id:{new_task_id}", *sorted(keys)))
        if "runs" in tables:
            connection.execute("UPDATE runs SET config_path=?", (config_path,))
        connection.commit()


def restore_package(package: Path, target: Path, *, new_identity: bool = False, expected_sha256: str = "",
                    cancel: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Publish a completely verified share copy; rejection or cancellation creates no target."""
    package, target = package.resolve(), target.expanduser().absolute()
    if target.exists() or target.is_symlink():
        raise FileExistsError("Restore target must be an empty directory")
    preview = preview_research_package(package, target, expected_sha256=expected_sha256,
                                       new_identity=new_identity)
    if preview["platform"] == "mismatch":
        raise ValueError("分享结果包平台与当前环境不匹配，请在同平台接收或重新导出分享包")
    if preview["space"] == "insufficient":
        raise OSError("磁盘空间不足，未创建恢复目标")
    target.parent.mkdir(parents=True, exist_ok=True)
    target = target.parent.resolve() / target.name
    with tempfile.TemporaryDirectory(prefix=".omnicrawler-share-", dir=target.parent) as temporary:
        stage = Path(temporary) / "restored"
        stage.mkdir()
        with zipfile.ZipFile(package) as archive:
            members, manifest, files = _manifest_and_members(archive)
            for name in sorted(files):
                if cancel is not None and cancel():
                    raise ShareRestoreCancelledError("分享结果包恢复已取消，未创建目标")
                destination = stage.joinpath(*PurePosixPath(name).parts)
                if destination.resolve() != stage and stage not in destination.resolve().parents:
                    raise ValueError("分享结果包成员路径越界")
                if copy_zip_member(archive, members[name], destination) != files[name]:
                    raise ValueError("分享结果包文件摘要校验失败")
        if _sha256(package) != preview["package_sha256"]:
            raise ValueError("分享结果包在恢复期间发生变化")
        if new_identity:
            project = stage / "project"
            restored_raw = yaml.safe_load((project / "config.redacted.yaml").read_text(encoding="utf-8")) or {}
            restored_meta = restored_raw.get("project") if isinstance(restored_raw, dict) else None
            meta: dict[str, Any] = restored_meta if isinstance(restored_meta, dict) else {}
            old_task_id = str(meta.get("task_id") or "")
            old_project = str(meta.get("name") or "")
            new_task_id = uuid.uuid4().hex
            for name in ("config.redacted.yaml", "config.source.redacted.yaml"):
                config_file = project / name
                if config_file.is_file():
                    config_file.write_bytes(_restore_new_identity(config_file.read_bytes(), new_task_id=new_task_id))
            state = project / "state.sqlite3"
            if state.is_file():
                _rekey_restored_identity(state, old_task_id, old_project, new_task_id,
                                         str(target / "project" / "config.redacted.yaml"))
        if target.exists() or target.is_symlink():
            raise FileExistsError("Restore target must be an empty directory")
        stage.rename(target)
    return {"restored": str(target), "files": len(files), "verified": True, "new_identity": new_identity,
            "package_sha256": preview["package_sha256"], "mode": preview["mode"], "platform": preview["platform"]}

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()
