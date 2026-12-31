from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import sqlite3
import stat
import tempfile
import time
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any

from ..core.archive_security import (
    DEFAULT_ZIP_READ_LIMITS,
    UnsafePackageError,
    copy_zip_member,
    read_zip_member,
    validate_zip_archive,
)
from ..core.config import AppConfig, load_config
from ..core.database_lease import database_maintenance, pending_restore_path
from ..core.file_lock import file_lock
from ..core.utils import atomic_write, utcnow
from ..quality.artifact_integrity import verify_artifacts
from ..security.security_audit import scan_config_text
from ..state import StateStore
from ..state.migrations import SCHEMA_VERSION
from .atomic_output import atomic_output
from .research_package import create_research_package
from .workspace_databases import is_sqlite_file, sqlite_file_payloads, sqlite_payload_stamp

WORKSPACE_FORMAT = 1


def _workspace_compression(sample: bytes) -> int:
    # Repetitive but legitimate workspace data must not become a package
    # rejected by the importer's compression budget. Preflight still verifies
    # the final archive, since a bounded sample cannot predict every member.
    if len(sample) >= 16 * 1024 and len(sample) > len(zlib.compress(sample)) * (DEFAULT_ZIP_READ_LIMITS.max_compression_ratio / 2):
        return zipfile.ZIP_STORED
    return zipfile.ZIP_DEFLATED
WORKSPACE_DIRECTORIES = (
    "config_versions", "raw", "attachments", "rules", "review", "logs", "output",
    "snapshots", "temp", "components",
)


def _workspace_zip_info(name: str, sample: bytes, *, posix_mode: int | None) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name)
    if posix_mode is not None:
        # Preserve ordinary executable/read/write flags, never special bits.
        info.create_system = 3
        info.external_attr = (stat.S_IFREG | (posix_mode & 0o777)) << 16
    info.compress_type = _workspace_compression(sample)
    return info


def _declared_static_locks(config: AppConfig, paths: list[Path]) -> set[Path]:
    """Whitelist only explicit local source files; never copy synchronization state."""
    source = config.section("source")
    entries = source.get("local_files")
    root = source.get("local_root") or ""
    if not isinstance(entries, list) or not isinstance(root, str):
        return set()
    base = config.path.parent / root
    explicit = {Path(os.path.abspath(base / os.path.expanduser(value))) for value in entries
                if isinstance(value, str) and value.lower().endswith(".lock")}
    workspace = config.workspace.resolve()
    owned = {workspace / name for name in (".session-use.lock", "run_control.lock", "worker-session.lock",
                                            ".updates/versions.lock")}
    return {path for path in paths if path in explicit and path not in owned
            and path.name.casefold() != ".registry.lock"
            and not path.name.casefold().endswith(".maintenance.lock")
            and not (path.parent == workspace and path.name.casefold().startswith(".page-markdown-"))}


def _reject_plaintext_config(config_path: Path) -> str:
    """导出前明文凭据扫描（S2.2.2）：命中即拒绝，避免凭据流出工作区包。"""
    text = config_path.read_text(encoding="utf-8", errors="replace")
    report = scan_config_text(text)
    if report["ok"]:
        return text
    lines = "、".join(str(item["line"]) for item in report["findings"])
    raise ValueError(
        f"配置文件包含 {len(report['findings'])} 处明文凭据（第 {lines} 行），"
        "已拒绝导出；请改用 secret:// 引用或环境变量。"
    )


def _configured_http_cookie_members(config: AppConfig, source_text: str) -> frozenset[str]:
    """Identify only a directly declared, literal name matching the loaded task."""
    settings = config.section("session")
    name = settings.get("name")
    if (settings.get("persist_cookies") is not True or type(name) is not str or not name
            or any(not (char.isalnum() or char in "-_") for char in name)):
        return frozenset()

    import yaml

    def member(node: Any, key: str) -> Any:
        if not isinstance(node, yaml.MappingNode):
            return None
        found = [
            value for label, value in node.value
            if isinstance(label, yaml.ScalarNode) and label.tag == "tag:yaml.org,2002:str" and label.value == key
        ]
        return found[0] if len(found) == 1 else None

    try:
        session = member(yaml.compose(source_text, Loader=yaml.SafeLoader), "session")
    except (yaml.YAMLError, RecursionError):
        return frozenset()
    flag, literal = member(session, "persist_cookies"), member(session, "name")
    if (not isinstance(flag, yaml.ScalarNode) or flag.tag != "tag:yaml.org,2002:bool"
            or flag.value.casefold() != "true" or not isinstance(literal, yaml.ScalarNode)
            or literal.tag != "tag:yaml.org,2002:str" or literal.value != name):
        return frozenset()

    from ..fetching.session import (
        COOKIE_JAR_PLAINTEXT_STAGING_SUFFIX,
        COOKIE_JAR_REPLACEMENT_STAGING_SUFFIX,
        cookie_session_filename,
    )

    jar = cookie_session_filename(name)
    return frozenset(map(os.path.normcase, (
        jar, jar + COOKIE_JAR_PLAINTEXT_STAGING_SUFFIX, jar + COOKIE_JAR_REPLACEMENT_STAGING_SUFFIX,
    )))


def _reject_local_login_state(
    workspace: Path, paths: Iterable[Path] | None = None, *, http_cookie_members: frozenset[str] = frozenset(),
) -> None:
    """Do not publish known host-bound login state as part of a personal transfer."""
    from ..fetching.session_state import SESSIONS_DIRNAME, is_storage_state_transfer_artifact

    sessions = workspace / SESSIONS_DIRNAME
    if paths is None:
        if sessions.is_symlink() or sessions.is_junction() or not sessions.is_dir():
            return  # Do not follow an unrelated linked session directory.
        try:
            paths = tuple(sessions.iterdir())
        except FileNotFoundError:
            return
    for path in paths:
        if path.parent != sessions:
            continue
        member = os.path.normcase(path.name)
        browser = is_storage_state_transfer_artifact(member)
        if not (browser or member in http_cookie_members) or not (path.is_symlink() or path.is_file()):
            continue
        if browser:
            detail = "工作区含本机浏览器登录会话快照，未生成迁移包。"
        else:
            detail = "工作区含本机 HTTP 登录会话或其暂存文件，未生成迁移包。"
        raise ValueError(detail + "请从不含登录会话的工作区副本打包，并在目标上重新登录。")


def _keep_current_permission_state(config_path: Path, restored: bytes) -> bytes:
    """Restore old config bytes except for project authorization state.

    A snapshot may predate a plugin/permission revocation. Restoring those old
    fields verbatim would undo the revocation. When the live and restored
    policy fields already agree, return the original bytes so normal rollback
    retains its byte-for-byte guarantee. Only when they differ do we copy the
    current (live) authorization fields into the restored YAML."""
    import yaml

    try:
        current = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        old = yaml.safe_load(restored.decode("utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return restored
    current = current if isinstance(current, dict) else {}
    old = old if isinstance(old, dict) else {}
    keys = ("permission_grants", "enabled_market_plugins", "approved_permissions")

    def policy(raw: dict[str, Any]) -> dict[str, Any]:
        plugins = raw.get("plugins")
        plugins = plugins if isinstance(plugins, dict) else {}
        grants = plugins.get("permission_grants")
        enabled = plugins.get("enabled_market_plugins")
        approved = plugins.get("approved_permissions")
        return {"permission_grants": deepcopy(grants) if isinstance(grants, dict) else {},
                "enabled_market_plugins": deepcopy(enabled) if isinstance(enabled, list) else [],
                "approved_permissions": deepcopy(approved) if isinstance(approved, list) else []}

    live, wanted = policy(current), policy(old)
    if live == wanted:
        return restored
    plugins = old.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}
        old["plugins"] = plugins
    for key in keys:
        plugins[key] = live[key]
    try:
        return yaml.safe_dump(old, allow_unicode=True, sort_keys=False).encode("utf-8")
    except (TypeError, ValueError, yaml.YAMLError):
        return restored


class WorkspaceManager:
    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.root = config.workspace.resolve()
        self.manifest_path = self.root / "workspace.json"

    def initialize(self) -> dict[str, Any]:
        self._recover_pending_rollback()
        self.root.mkdir(parents=True, exist_ok=True)
        for name in WORKSPACE_DIRECTORIES:
            (self.root / name).mkdir(parents=True, exist_ok=True)
        manifest = self.manifest()
        manifest.update({
            "format": WORKSPACE_FORMAT, "project": self.config.project_name,
            "config_path": str(self.config.path), "updated_at": utcnow(),
            "directories": list(WORKSPACE_DIRECTORIES),
        })
        atomic_write(self.manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2).encode())
        return manifest

    def manifest(self) -> dict[str, Any]:
        try:
            value = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"created_at": utcnow()}
        return value if isinstance(value, dict) else {"created_at": utcnow()}

    def package(self, target: Path, *, kind: str = "full") -> dict[str, Any]:
        source_text = _reject_plaintext_config(self.config.path)
        if kind in {"full", "complete"}:
            names = _configured_http_cookie_members(self.config, source_text)
            return self._full_package(target, include_outputs=kind == "complete", http_cookie_members=names)
        if kind == "support":
            return create_research_package(self.config, target, include_raw=False, include_artifacts=False)
        if kind != "config":
            raise ValueError("工作区包类型必须是full、complete、config或support")
        payload = self.config.path.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        with atomic_output(target, {}) as staged:
            with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("project/config.yaml", payload)
                archive.writestr("omnicrawler-package.json", json.dumps({
                    "format": 1, "kind": "config-only", "files": {"project/config.yaml": digest}
                }, ensure_ascii=False, indent=2))
            archive_digest = _sha256(staged)
        return {"created": str(target), "kind": kind, "files": 1, "sha256": archive_digest}

    @staticmethod
    def import_package(package: Path, destination: Path, *, expected_sha256: str = "") -> dict[str, Any]:
        from .workspace_import import import_package
        return import_package(package, destination, expected_sha256=expected_sha256)

    def _full_package(self, target: Path, *, include_outputs: bool = False,
                      http_cookie_members: frozenset[str] = frozenset()) -> dict[str, Any]:
        _reject_local_login_state(self.root, http_cookie_members=http_cookie_members)
        target = target.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        os.close(descriptor)
        staged = Path(temporary)
        try:
            result = self._write_full_package(
                staged, exclude=target, include_outputs=include_outputs, http_cookie_members=http_cookie_members,
            )
            metadata_names = ("omnicrawler-package.json", "project/config.yaml", "project/workspace.json")
            try:
                with zipfile.ZipFile(staged) as archive:
                    members = validate_zip_archive(archive, required=metadata_names, limits=DEFAULT_ZIP_READ_LIMITS)
                    if any(members[name].file_size > DEFAULT_ZIP_READ_LIMITS.max_manifest_bytes
                           for name in metadata_names):
                        raise UnsafePackageError("workspace metadata exceeds import size limit")
            except UnsafePackageError as exc:
                raise ValueError(f"Workspace archive is not restorable within import limits: {exc}") from exc
            os.replace(staged, target)
            return {**result, "created": str(target)}
        finally:
            staged.unlink(missing_ok=True)

    def _write_full_package(self, target: Path, *, exclude: Path, include_outputs: bool = False,
                            http_cookie_members: frozenset[str] = frozenset()) -> dict[str, Any]:
        self.initialize()
        target = target.resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        hashes: dict[str, str] = {}
        file_count = 0
        paths = sorted(item for item in self.root.rglob("*") if item.is_file())
        _reject_local_login_state(self.root, paths, http_cookie_members=http_cookie_members)
        static_locks = _declared_static_locks(self.config, paths)
        for path in paths:
            if path.is_symlink() or any(parent.is_symlink() or parent.is_junction() for parent in path.parents if self.root in parent.parents):
                raise ValueError("工作区打包不支持链接到其它位置的文件")
        with tempfile.TemporaryDirectory(prefix="omnicrawler-full-package-") as temporary:
            database_snapshots: dict[Path, Path] = {}
            candidates = {
                path for path in paths if path.suffix in {".sqlite3", ".sqlite", ".db"}
                and path not in {target, exclude} and (include_outputs or path.relative_to(self.root).parts[0] != "output")
                and is_sqlite_file(path)
            }

            def _snapshot(database: Path) -> None:
                copied = Path(temporary) / f"database-{len(database_snapshots)}.sqlite3"
                _backup_database(database, copied)
                database_snapshots[database] = copied

            # A logical SQLite backup folds in committed WAL, but can change file
            # bytes even for a closed database. Preserve the actual input/evidence
            # for a byte-oriented file source; do not "backup" it as a live store.
            state = self.root / "state.sqlite3"
            if state in candidates:
                candidates.remove(state)
                _snapshot(state)
            payloads = sqlite_file_payloads(self.config, candidates, database_snapshots.get(state))
            for database in sorted(candidates - payloads):
                _snapshot(database)
            with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:

                def _add_bytes(name: str, payload: bytes) -> None:
                    nonlocal file_count
                    hashes[name] = hashlib.sha256(payload).hexdigest()
                    archive.writestr(name, payload, compress_type=_workspace_compression(payload))
                    file_count += 1

                def _add_file(name: str, path: Path, *, mode_from: Path | None = None) -> None:
                    # S2.5.17：流式写出，多 GB 文件不整读内存
                    nonlocal file_count
                    digest = hashlib.sha256()
                    stamp = sqlite_payload_stamp(path) if path in payloads else None
                    with path.open("rb") as source:
                        sample = source.read(128 * 1024)
                        mode = None
                        if os.name == "posix":
                            # A logical database backup supplies the contents, not the original permissions.
                            mode = (mode_from.stat() if mode_from is not None else os.fstat(source.fileno())).st_mode
                        info = _workspace_zip_info(name, sample, posix_mode=mode)
                        with archive.open(info, "w", force_zip64=True) as member:
                            digest.update(sample)
                            member.write(sample)
                            while chunk := source.read(1 << 20):
                                digest.update(chunk)
                                member.write(chunk)
                    if stamp is not None and sqlite_payload_stamp(path) != stamp:
                        raise ValueError(f"SQLite 输入或证据在读取期间已变化：{path.name}；请使用静态副本，再重新打包")
                    hashes[name] = digest.hexdigest()
                    file_count += 1

                _add_bytes("project/config.yaml", self.config.path.read_bytes())
                _add_bytes("project/workspace.json", self.manifest_path.read_bytes())
                for path in paths:
                    if path.resolve() in {target, exclude} or path in database_snapshots:
                        continue
                    relative = path.relative_to(self.root).as_posix()
                    if path.is_symlink() or any(parent.is_symlink() or parent.is_junction() for parent in path.parents if self.root in parent.parents):
                        raise ValueError("工作区打包不支持链接到其它位置的文件")
                    if (path.name.lower().endswith(".lock") and path not in static_locks) or path.name.endswith((
                        "-wal", "-shm", ".restore.pending.json",
                    )) or any(
                        part.endswith(".leases") for part in path.relative_to(self.root).parts
                    ):
                        continue
                    if not include_outputs and relative.split("/", 1)[0] == "output":
                        continue  # S2.5.17：排除旧导出，避免重复与体积
                    _add_file(f"project/workspace/{relative}", path)
                for database, copied in database_snapshots.items():
                    _add_file(f"project/workspace/{database.relative_to(self.root).as_posix()}", copied, mode_from=database)
                manifest = {
                    "format": 1, "kind": "full-workspace", "created_at": utcnow(), "files": hashes,
                    "workspace_origin": str(self.root), "config_origin": str(self.config.path),
                    "project_root_origin": str(self.config.root),
                    "platform": {"system": platform.system().lower(), "machine": platform.machine().lower()},
                    "exports_included": include_outputs,
                }
                payload = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
                archive.writestr(
                    "omnicrawler-package.json", payload, compress_type=_workspace_compression(payload),
                )
        return {"created": str(target), "kind": "full", "files": file_count, "sha256": _sha256(target)}

    def health(self) -> dict[str, Any]:
        self.initialize()
        database = self.root / "state.sqlite3"
        db_status = "not_started"
        artifact_report: dict[str, Any] = {"ok": True, "total": 0}
        if database.is_file():
            connection = sqlite3.connect(database)
            try:
                db_status = str(connection.execute("PRAGMA integrity_check").fetchone()[0])
            finally:
                connection.close()
            with StateStore(database) as state:
                artifact_report = verify_artifacts(state, workspace=self.root)
        usage = shutil.disk_usage(self.root)
        temporary = [str(path) for path in (self.root / "temp").rglob("*") if path.is_file()]
        missing_directories = [name for name in WORKSPACE_DIRECTORIES if not (self.root / name).is_dir()]
        return {
            "ok": db_status in {"not_started", "ok"} and artifact_report.get("ok", False) and not missing_directories,
            "database": db_status, "artifacts": artifact_report,
            "disk": {"free": usage.free, "total": usage.total},
            "temporary_files": temporary, "missing_directories": missing_directories,
            "component_manifest": str(self.root / "components" / "installed.json"),
        }

    def snapshot(self, reason: str) -> Path:
        self.initialize()
        stamp = utcnow().replace(":", "-").replace("+", "_") + f"-{time.time_ns()}"
        target = self.root / "snapshots" / f"snapshot-{stamp}.zip"
        with tempfile.TemporaryDirectory(prefix="omnicrawler-workspace-") as temporary:
            stage = Path(temporary)
            shutil.copy2(self.config.path, stage / "config.yaml")
            if (self.root / "state.sqlite3").is_file():
                source = sqlite3.connect(self.root / "state.sqlite3")
                destination = sqlite3.connect(stage / "state.sqlite3")
                try:
                    source.backup(destination)
                finally:
                    destination.close()
                    source.close()
            output_files = _output_file_hashes(self.root)
            current_files = _current_file_hashes(self.root)
            (stage / "snapshot.json").write_text(json.dumps({
                "reason": reason, "created_at": utcnow(), "app_compatibility": "1.3+",
                "files": {path.name: _sha256(path) for path in stage.iterdir() if path.is_file()},
                "output": output_files,
                "current": current_files,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            # Rollback accepts files directly in snapshots/. Keep the in-progress
            # archive outside that set, but on the same filesystem for publication.
            with tempfile.TemporaryDirectory(prefix=".pending-snapshot-", dir=target.parent) as pending:
                staged = Path(pending) / "archive.partial"
                with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED) as archive:
                    for path in stage.iterdir():
                        if path.is_file():
                            archive.write(path, path.name,
                                          compress_type=_workspace_compression(_file_sample(path)))
                    for relative in sorted(output_files):
                        member_path = self.root / "output" / Path(*relative.split("/"))
                        archive.write(member_path, "output/" + relative,
                                      compress_type=_workspace_compression(_file_sample(member_path)))
                    for relative in sorted(current_files or {}):
                        member_path = self.root / "current" / Path(*relative.split("/"))
                        archive.write(member_path, "current/" + relative,
                                      compress_type=_workspace_compression(_file_sample(member_path)))
                with zipfile.ZipFile(staged) as check:
                    validate_zip_archive(check, required=("config.yaml",))
                staged.replace(target)
        return target

    def transactional_upgrade(self, operation: Callable[[], Any]) -> dict[str, Any]:
        snapshot = self.snapshot("before_upgrade")
        try:
            result = operation()
        except Exception:
            self.rollback(snapshot)
            raise
        return {"snapshot": str(snapshot), "result": result}

    @contextmanager
    def _staged_snapshot(
        self, snapshot: Path, *, restoring_original: bool = False
    ) -> Iterator[tuple[bytes, Path | None, Path | None, Path | None, bool | None]]:
        with tempfile.TemporaryDirectory(prefix="omnicrawler-restore-") as temporary:
            stage = Path(temporary)
            output_stage: Path | None = None
            current_stage: Path | None = None
            current_present: bool | None = None
            try:
                with zipfile.ZipFile(snapshot) as archive:
                    members = validate_zip_archive(archive, required=("config.yaml",))
                    config = read_zip_member(archive, members["config.yaml"],
                                             maximum_bytes=DEFAULT_ZIP_READ_LIMITS.max_manifest_bytes)
                    staged_config = stage / "config.yaml"
                    staged_config.write_bytes(config)
                    load_config(self.config.path, yaml_text=config.decode("utf-8"))
                    database: Path | None = None
                    if "state.sqlite3" in members:
                        database = stage / "state.sqlite3"
                        copy_zip_member(archive, members["state.sqlite3"], database)
                        with closing(sqlite3.connect(database)) as connection:
                            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                                raise ValueError("快照数据库完整性校验失败")
                            # A journal preimage only restores the exact state that existed before
                            # the attempted rollback. Rejecting it could strand a mixed config/DB.
                            if not restoring_original:
                                version = connection.execute("PRAGMA user_version").fetchone()[0]
                                if version > SCHEMA_VERSION:
                                    raise ValueError(f"快照数据库版本 {version} 高于当前支持的 {SCHEMA_VERSION}；请升级程序")
                    output_metadata: object = None
                    current_key_present = False
                    current_metadata: object = None
                    if "snapshot.json" in members:
                        metadata = json.loads(read_zip_member(archive, members["snapshot.json"],
                                                              maximum_bytes=DEFAULT_ZIP_READ_LIMITS.max_manifest_bytes))
                        expected = metadata.get("files") if isinstance(metadata, dict) else None
                        if expected is not None:
                            actual = {path.name: _sha256(path) for path in stage.iterdir() if path.is_file()}
                            if expected != actual:
                                raise ValueError("快照文件哈希校验失败")
                        if isinstance(metadata, dict) and "output" in metadata:
                            output_metadata = metadata["output"]
                        if isinstance(metadata, dict) and "current" in metadata:
                            current_key_present = True
                            current_metadata = metadata["current"]
                    temp_root = self.root / "temp"
                    if output_metadata is not None:
                        output_stage = _stage_snapshot_tree(archive, members, output_metadata, "output", temp_root)
                    elif any(name.startswith("output/") for name in members):
                        raise ValueError("快照输出清单缺失")
                    if current_key_present:
                        if current_metadata is None:
                            current_present = False
                        else:
                            current_present = True
                            current_stage = _stage_snapshot_tree(archive, members, current_metadata, "current", temp_root)
                    elif any(name.startswith("current/") for name in members):
                        raise ValueError("快照当前数据集清单缺失")
                yield config, database, output_stage, current_stage, current_present
            finally:
                if output_stage is not None:
                    shutil.rmtree(output_stage, ignore_errors=True)
                if current_stage is not None:
                    shutil.rmtree(current_stage, ignore_errors=True)

    def _apply_staged(self, config: bytes, database: Path | None) -> None:
        destination = self.root / "state.sqlite3"
        if database is not None:
            _backup_database(database, destination)
        else:
            for path in (destination, Path(str(destination) + "-wal"), Path(str(destination) + "-shm")):
                path.unlink(missing_ok=True)
        atomic_write(self.config.path, config)

    def _apply_derived(self, name: str, staged: Path | None, *, present: bool = True) -> None:
        target = self.root / name
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise ValueError(f"工作区{name}路径不是可替换目录")
        if target.exists():
            shutil.rmtree(target)
        if not present:
            return
        if staged is None:
            raise ValueError(f"缺少工作区{name}快照")
        os.replace(staged, target)

    def _apply_output(self, staged: Path) -> None:
        self._apply_derived("output", staged)

    def _recover_pending_rollback(self) -> bool:
        pending = pending_restore_path(self.root / "state.sqlite3")
        if not pending.exists():
            return False
        with database_maintenance(self.root / "state.sqlite3"):
            record = json.loads(pending.read_text(encoding="utf-8"))
            preserved = (self.root / "snapshots" / str(record.get("preserved", ""))).resolve()
            if preserved.parent != (self.root / "snapshots").resolve() or not preserved.is_file():
                raise ValueError("回滚恢复快照缺失或路径无效")
            if _sha256(preserved) != record.get("sha256"):
                raise ValueError("回滚恢复快照已改变")
            with self._staged_snapshot(preserved, restoring_original=True) as (config, database, output, current, current_present):
                if output is not None:
                    self._apply_output(output)
                if current_present is not None:
                    self._apply_derived("current", current, present=current_present)
                self._apply_staged(config, database)
            pending.unlink()
        return True

    def rollback(self, snapshot: Path) -> dict[str, Any]:
        with file_lock(self.root / ".export-delivery.lock", busy_message="同一工作区正在交付，请稍后重试"):
            return self._rollback(snapshot)

    def _rollback(self, snapshot: Path) -> dict[str, Any]:
        self._recover_pending_rollback()
        snapshot = snapshot.resolve()
        if snapshot.parent != (self.root / "snapshots").resolve() or not snapshot.is_file():
            raise ValueError("只能回滚当前工作区snapshots目录中的有效快照")
        with self._staged_snapshot(snapshot) as (config, database, output, current, current_present):
            config = _keep_current_permission_state(self.config.path, config)
            with database_maintenance(self.root / "state.sqlite3"):
                preserved = self.snapshot("before_rollback")
                pending = pending_restore_path(self.root / "state.sqlite3")
                atomic_write(pending, json.dumps({"preserved": preserved.name, "sha256": _sha256(preserved)},
                                                ensure_ascii=False).encode())
                try:
                    if output is not None:
                        self._apply_output(output)
                    if current_present is not None:
                        self._apply_derived("current", current, present=current_present)
                    self._apply_staged(config, database)
                except BaseException:
                    # The journal remains if compensation also fails, blocking stores
                    # until health/rollback can restore the original pair on restart.
                    with self._staged_snapshot(preserved, restoring_original=True) as (old_config, old_database, old_output, old_current, old_current_present):
                        if old_output is not None:
                            self._apply_output(old_output)
                        if old_current_present is not None:
                            self._apply_derived("current", old_current, present=old_current_present)
                        self._apply_staged(old_config, old_database)
                    pending.unlink()
                    raise
                pending.unlink()
        return {"restored": str(snapshot), "rollback_snapshot": str(preserved)}


def _snapshot_output_parts(name: object) -> tuple[str, ...]:
    if (not isinstance(name, str) or not name or name.startswith("/")
            or "\\" in name or ":" in name):
        raise ValueError("快照输出路径无效")
    parts = tuple(name.split("/"))
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError("快照输出路径无效")
    return parts


def _file_sample(path: Path, limit: int = 64 * 1024) -> bytes:
    with path.open("rb") as handle:
        return handle.read(limit)


def _output_file_hashes(root: Path) -> dict[str, str]:
    directory = root / "output"
    if not directory.is_dir():
        return {}
    result: dict[str, str] = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if any(part.startswith(".delivery-") for part in relative.parts):
            continue
        if path.is_symlink():
            raise ValueError("工作区输出目录不能包含符号链接")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("工作区输出目录包含不支持的文件类型")
        result[relative.as_posix()] = _sha256(path)
    return result


def _current_file_hashes(root: Path) -> dict[str, str] | None:
    directory = root / "current"
    if not os.path.lexists(directory):
        return None
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("工作区当前数据集路径无效")
    result: dict[str, str] = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory)
        if relative.parts and relative.parts[0].startswith(".current"):
            continue
        if path.is_symlink():
            raise ValueError("工作区当前数据集不能包含符号链接")
        if path.is_dir():
            continue
        if not path.is_file():
            raise ValueError("工作区当前数据集包含不支持的文件类型")
        result[relative.as_posix()] = _sha256(path)
    return result


def _stage_snapshot_tree(
    archive: zipfile.ZipFile, members: dict[str, zipfile.ZipInfo], metadata: object,
    name: str, temp_root: Path,
) -> Path:
    if not isinstance(metadata, dict):
        raise ValueError(f"快照{name}清单无效")
    temp_root.mkdir(parents=True, exist_ok=True)
    staged = Path(tempfile.mkdtemp(prefix=f".restore-{name}-", dir=temp_root))
    listed: set[str] = set()
    try:
        for key, expected_digest in metadata.items():
            parts = _snapshot_output_parts(key)
            relative = PurePosixPath(*parts).as_posix()
            if relative in listed:
                raise ValueError(f"快照{name}清单重复")
            listed.add(relative)
            info = members.get(name + "/" + relative)
            if info is None or info.is_dir():
                raise ValueError(f"快照{name}文件缺失")
            destination = staged.joinpath(*parts)
            actual_digest = copy_zip_member(archive, info, destination)
            if actual_digest != expected_digest:
                raise ValueError(f"快照{name}文件哈希校验失败")
        prefix = name + "/"
        extras = [member for member, info in members.items()
                  if member.startswith(prefix) and not info.is_dir()
                  and member[len(prefix):] not in listed]
        if extras:
            raise ValueError(f"快照含未登记{name}文件")
        return staged
    except BaseException:
        shutil.rmtree(staged, ignore_errors=True)
        raise


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _backup_database(source_path: Path, destination_path: Path) -> None:
    deadline = time.monotonic() + 30

    def progress(status: int, remaining: int, total: int) -> None:
        if time.monotonic() >= deadline:
            raise RuntimeError("数据库备份或恢复等待超时；请停止占用数据库的外部程序")

    with closing(sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as source:
        with closing(sqlite3.connect(destination_path, timeout=1)) as destination:
            source.backup(destination, pages=256, progress=progress, sleep=0.05)
            destination.execute("PRAGMA wal_checkpoint(TRUNCATE)")
