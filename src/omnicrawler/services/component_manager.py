from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from ..core.archive_security import (
    DEFAULT_ZIP_READ_LIMITS,
    copy_zip_member,
    read_zip_member,
    validate_zip_archive,
)
from ..core.file_lock import file_lock
from ..core.utils import atomic_write, utcnow
from .component_compatibility import check_registry, dependency
from .component_registry import (
    commit_document,
    contained_path,
    read_document,
    recover_document,
    registry_lock,
    safe_identifier,
)


@dataclass(frozen=True, slots=True)
class ComponentInfo:
    name: str
    version: str
    purpose: str
    edition: str
    download_bytes: int
    disk_bytes: int
    dependencies: tuple[str, ...]
    uninstall_impact: str
    files: dict[str, str]
    core_version: str = ""
    platforms: tuple[str, ...] = ()
    architectures: tuple[str, ...] = ()
    runtime: dict[str, Any] = field(default_factory=dict)


class ComponentManager:
    def __init__(self, root: Path, *, trusted_public_key: bytes | None = None) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest_path = self.root / "installed.json"
        self.trusted_public_key = trusted_public_key

    def list(self) -> list[dict[str, Any]]:
        with registry_lock(self.root):
            recover_document(self.root)
            return [self._public_entry(entry) for entry in self._installed().values()]

    def inspect_package(self, package: Path, *, allow_unsigned: bool = False) -> ComponentInfo:
        package = package.resolve()
        with zipfile.ZipFile(package) as archive:
            members = validate_zip_archive(
                archive, required=("component.json",), limits=DEFAULT_ZIP_READ_LIMITS
            )
            manifest_bytes = read_zip_member(
                archive, members["component.json"], maximum_bytes=DEFAULT_ZIP_READ_LIMITS.max_manifest_bytes
            )
            raw = json.loads(manifest_bytes)
            if not isinstance(raw, dict):
                raise ValueError("组件清单格式无效")
            safe_identifier(str(raw.get("name", "")))
            safe_identifier(str(raw.get("version", "")))
            signature = raw.pop("signature", "")
            canonical = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
            if self.trusted_public_key:
                _verify_ed25519(self.trusted_public_key, canonical, str(signature))
            elif not allow_unsigned:
                # 配置问题（不是包的问题）：提示放哪把钥匙，而不是笼统拒绝。
                raise ValueError(
                    "未配置组件受信公钥（信任根），无法验证组件签名。"
                    "请把 component_trust.pub.pem 放到 configs/ 或数据目录，"
                    "或用 OMNICRAWL_COMPONENT_TRUST 指向它（--allow-unsigned 仅供本地开发）。"
                )
            files = raw.get("files", {})
            if not isinstance(files, dict):
                raise ValueError("组件files清单无效")
            for name, expected in files.items():
                _safe_component_path(str(name))
                if not isinstance(expected, str) or not re.fullmatch(r"[a-f0-9]{64}", expected):
                    raise ValueError("组件文件哈希格式无效")
                info = members.get(str(name))
                if info is None or info.is_dir():
                    raise ValueError(f"组件包缺少文件: {name}")
                if _hash_zip_member(archive, info) != expected:
                    raise ValueError(f"组件文件哈希不匹配: {name}")
            for key in ("dependencies", "platforms", "architectures"):
                if not isinstance(raw.get(key, []), list) or not all(isinstance(item, str) for item in raw.get(key, [])):
                    raise ValueError(f"组件{key}清单无效")
            for requirement in raw.get("dependencies", []):
                dependency(requirement)
            runtime = raw.get("runtime", {})
            if not isinstance(runtime, dict):
                raise ValueError("组件runtime清单无效")
            if runtime:
                # 条目 11：引擎白名单来自 pdfx 的注册表，不再写死两个字面量。
                # 这样新引擎（如 Xiaomi-OCR-0）的组件包**能装进来**；
                # 协议名仍固定为 ocr-file-v1——那是文件协议，与引擎无关。
                if runtime.get("protocol") != "ocr-file-v1":
                    raise ValueError("不支持的组件运行协议")
                declared_engine = str(runtime.get("engine", "")).strip().lower()
                from .ocr_engines import component_engine_names

                known_engines = component_engine_names()
                if declared_engine not in known_engines:
                    raise ValueError(
                        f"组件声明的引擎 {declared_engine!r} 未注册；"
                        f"当前已注册: {', '.join(known_engines)}"
                    )
                entrypoint = str(runtime.get("entrypoint", ""))
                _safe_component_path(entrypoint)
                if entrypoint not in files or not isinstance(runtime.get("model_license"), str) or not runtime["model_license"].strip():
                    raise ValueError("OCR组件必须声明已校验入口和模型许可")
            declared_disk = raw.get("disk_bytes", 0)
            if type(declared_disk) is not int or declared_disk < 0:
                raise ValueError("组件磁盘需求必须是非负整数")
            payload_disk = sum(members[name].file_size for name in files)
        return ComponentInfo(
            name=str(raw["name"]), version=str(raw["version"]), purpose=str(raw.get("purpose", "")),
            edition=str(raw.get("edition", "optional")), download_bytes=package.stat().st_size,
            disk_bytes=max(declared_disk, payload_disk), dependencies=tuple(str(item) for item in raw.get("dependencies", [])),
            uninstall_impact=str(raw.get("uninstall_impact", "依赖此组件的任务将无法运行")),
            files={str(key): str(value) for key, value in files.items()},
            core_version=str(raw.get("core_version", "")),
            platforms=tuple(raw.get("platforms", [])), architectures=tuple(raw.get("architectures", [])),
            runtime=runtime,
        )

    def registry_digest(self) -> str:
        with registry_lock(self.root):
            recover_document(self.root)
            return self._registry_digest_locked()

    def _registry_digest_locked(self) -> str:
        payload = json.dumps(self._installed(), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(payload).hexdigest()

    def _require_reviewed_registry(self, expected: str) -> None:
        if expected and expected != self._registry_digest_locked():
            raise ValueError("组件状态已变化，请重新读取并确认")

    def import_offline(self, package: Path, *, allow_unsigned: bool = False,
                       expected_registry_sha256: str = "", expected_package_sha256: str = "") -> dict[str, Any]:
        with registry_lock(self.root):
            recover_document(self.root)
            self._require_reviewed_registry(expected_registry_sha256)
            return self._import_locked(package, allow_unsigned=allow_unsigned, expected_package_sha256=expected_package_sha256)

    def _import_locked(self, package: Path, *, allow_unsigned: bool, expected_package_sha256: str = "") -> dict[str, Any]:
        # Use the same private package bytes for signature verification and extraction.
        staging = contained_path(self.root, ".staging")
        staging.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=staging) as temporary:
            snapshot = Path(temporary) / "package.ocp"
            if shutil.disk_usage(self.root).free < package.stat().st_size:
                raise OSError("磁盘空间不足，无法暂存组件包")
            shutil.copyfile(package, snapshot)
            if expected_package_sha256 and _sha256(snapshot) != expected_package_sha256:
                raise ValueError("组件包已变化，请重新检查并确认")
            return self._install_snapshot(snapshot, allow_unsigned=allow_unsigned)

    def _install_snapshot(self, package: Path, *, allow_unsigned: bool) -> dict[str, Any]:
        info = self.inspect_package(package, allow_unsigned=allow_unsigned)
        installed = self._installed()
        if any(name.casefold() == info.name.casefold() and name != info.name for name in installed):
            raise ValueError("组件名称在不区分大小写的文件系统中冲突")
        proposed = {**installed, info.name: asdict(info)}
        check_registry(proposed)
        target = contained_path(self.root, f"{info.name}/{info.version}")
        if target.exists():
            if installed.get(info.name, {}).get("version") == info.version:
                raise FileExistsError(f"组件版本已安装: {info.name} {info.version}")
            # An interrupted activation or retained version is reusable only if
            # every byte and the complete file set match the newly verified package.
            actual_files = {path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()}
            if actual_files != set(info.files):
                raise ValueError("保留组件目录与受信包文件集合不一致")
            self._verify_files({**asdict(info), "path": target.relative_to(self.root).as_posix()})
        else:
            if shutil.disk_usage(self.root).free < info.disk_bytes:
                raise OSError("磁盘空间不足，无法安装组件")
            payload_root = package.parent / "payload"
            payload_root.mkdir()
            with zipfile.ZipFile(package) as archive:
                members = validate_zip_archive(
                    archive, required=("component.json",), limits=DEFAULT_ZIP_READ_LIMITS
                )
                for name in info.files:
                    relative = _safe_component_path(name)
                    destination = contained_path(self.root, str(payload_root.joinpath(*relative.parts)))
                    member = members.get(name)
                    if member is None or member.is_dir():
                        raise ValueError(f"组件包缺少文件: {name}")
                    if copy_zip_member(archive, member, destination) != info.files[name]:
                        raise ValueError(f"组件文件哈希不匹配: {name}")
            target.parent.mkdir(exist_ok=True)
            payload_root.replace(target)
        # Preserve the original signature outside the payload file set. Runtime
        # lookup re-verifies it against the current trust root, not installed.json.
        with zipfile.ZipFile(package) as archive:
            manifest_bytes = archive.read("component.json")
        signed_manifest = contained_path(self.root, f".manifests/{info.name}/{info.version}.json")
        signed_manifest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(signed_manifest, manifest_bytes)
        previous = {info.name: installed[info.name]} if info.name in installed else {}
        installed[info.name] = {**asdict(info), "dependencies": list(info.dependencies), "path": target.relative_to(self.root).as_posix(), "installed_at": utcnow()}
        self._save(installed, previous)
        return self._public_entry(installed[info.name])

    def stage_resumable(self, source: Path, expected_sha256: str, *, chunk_size: int = 1024 * 1024) -> dict[str, Any]:
        """Stage one SHA-bound file without replacing an earlier, distinct completion."""
        source = source.resolve()
        expected = expected_sha256.casefold()
        if not re.fullmatch(r"[0-9a-f]{64}", expected) or chunk_size < 1 or source.name.casefold().endswith(".partial"):
            raise ValueError("组件暂存需要有效的 SHA-256、分块大小及非保留文件名")

        # A lengthy file copy must not hold the active component registry lock.
        lock_path = self.root / ".stage-copy.lock"
        lock_info = _stage_path(lock_path)
        if lock_info is not None and lock_info.st_nlink != 1:
            raise ValueError("组件暂存锁不是独立文件")
        with file_lock(lock_path, busy_message="组件暂存正在使用，请稍后重试"):
            return self._stage_locked(source, expected, chunk_size)

    def _stage_locked(self, source: Path, expected: str, chunk_size: int) -> dict[str, Any]:
        downloads = self.root / ".downloads"
        if _stage_path(downloads, directory=True) is None:
            downloads.mkdir()
        partial = downloads / f"{source.name}.partial"
        completed = downloads / source.name
        ready = _stage_path(completed)
        if ready is not None:
            if _sha256(completed) != expected:
                raise FileExistsError("同名组件已暂存，摘要不同，不会覆盖")
            return {"package": str(completed), "resumed_from": ready.st_size, "bytes": ready.st_size}

        staged = _stage_path(partial)
        offset = staged.st_size if staged is not None else 0
        if staged is not None and staged.st_nlink != 1:
            raise ValueError("组件暂存文件不是独立文件")
        _append_stage(source, partial, expected, staged, chunk_size)
        _publish_stage(partial, completed)
        return {"package": str(completed), "resumed_from": offset, "bytes": completed.stat().st_size}

    def uninstall(self, name: str, *, expected_registry_sha256: str = "") -> dict[str, Any]:
        safe_identifier(name)
        with registry_lock(self.root):
            recover_document(self.root)
            self._require_reviewed_registry(expected_registry_sha256)
            return self._uninstall_locked(name)

    def _uninstall_locked(self, name: str) -> dict[str, Any]:
        installed = self._installed()
        if name not in installed:
            raise KeyError(f"组件未安装: {name}")
        dependents = [item for item, value in installed.items() if any(dependency(raw)[0] == name for raw in value.get("dependencies", []))]
        if dependents:
            raise ValueError("以下组件仍依赖它: " + ", ".join(dependents))
        entry = installed.pop(name)
        path = self._entry_path(entry)
        self._save(installed, {name: entry})
        # Keep immutable bytes for rollback and tasks already using this version.
        return {"uninstalled": name, "recoverable_from": str(path), "impact": entry.get("uninstall_impact", "")}

    def rollback(self, name: str, *, expected_registry_sha256: str = "") -> dict[str, Any]:
        safe_identifier(name)
        with registry_lock(self.root):
            recover_document(self.root)
            self._require_reviewed_registry(expected_registry_sha256)
            return self._rollback_locked(name)

    def _rollback_locked(self, name: str) -> dict[str, Any]:
        rollback = contained_path(self.root, f".rollback/{name}.json")
        if not rollback.is_file():
            raise FileNotFoundError(f"组件没有可用回滚版本: {name}")
        installed = self._installed()
        entry = read_document(rollback)
        if entry.get("name") != name:
            raise ValueError("组件回滚名称与清单不一致")
        signed_manifest_digest = self._verify_rollback_manifest(entry)
        self._verify_files(entry)
        check_registry({**installed, name: entry})
        previous = {name: installed[name]} if name in installed else {}
        installed[name] = {**entry, "rolled_back_at": utcnow()}
        self._save(installed, previous)
        result = self._public_entry(installed[name])
        if signed_manifest_digest is not None:
            result["restored_signed_manifest_sha256"] = signed_manifest_digest
        return result

    def _verify_rollback_manifest(self, entry: dict[str, Any]) -> str | None:
        """Bind a trusted restore to its old manifest under the current trust root."""
        public_key = self.trusted_public_key
        name = safe_identifier(str(entry["name"]))
        version = safe_identifier(str(entry["version"]))
        manifests = self.root / ".manifests"
        directory = manifests / name
        path = directory / f"{version}.json"
        if _stage_path(manifests, directory=True) is None or _stage_path(directory, directory=True) is None:
            raise ValueError("缺少受信回滚组件清单，未激活旧版本")
        prior = _stage_path(path)
        maximum = DEFAULT_ZIP_READ_LIMITS.max_manifest_bytes
        if prior is None or prior.st_size > maximum:
            raise ValueError("缺少可用的受信回滚组件清单，未激活旧版本")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode) or not opened.st_ino
                    or not os.path.samestat(prior, opened)):
                raise ValueError("受信回滚组件清单已变化，未激活旧版本")
            manifest_bytes = stream.read(maximum + 1)
            settled = os.fstat(stream.fileno())
        if (len(manifest_bytes) > maximum or len(manifest_bytes) != opened.st_size
                or settled.st_size != opened.st_size or settled.st_mtime_ns != opened.st_mtime_ns):
            raise ValueError("受信回滚组件清单已变化，未激活旧版本")
        signed = json.loads(manifest_bytes)
        if not isinstance(signed, dict):
            raise ValueError("受信回滚组件清单无效，未激活旧版本")
        signature = signed.pop("signature", "")
        if public_key is None:
            if signature != "":
                raise ValueError("当前缺少回滚组件的信任根，未激活旧签名版本")
            return None  # Legacy unsigned development does not gain trust evidence.
        canonical = json.dumps(signed, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        _verify_ed25519(public_key, canonical, str(signature))
        if str(signed.get("name")) != name or str(signed.get("version")) != version:
            raise ValueError("回滚组件身份不符合受信清单，未激活旧版本")
        defaults = {"files": {}, "dependencies": [], "platforms": [], "architectures": [],
                    "runtime": {}, "core_version": ""}
        if not isinstance(entry.get("files"), dict):
            raise ValueError("回滚组件缺少有效文件清单，未激活旧版本")
        trusted = {field: signed.get(field, default) for field, default in defaults.items()}
        trusted["core_version"] = str(trusted["core_version"])
        restoring = {field: entry.get(field, default) for field, default in defaults.items()}
        if json.dumps(trusted, sort_keys=True) != json.dumps(restoring, sort_keys=True):
            raise ValueError("回滚组件文件或依赖锁约束不符合受信清单，未激活旧版本")
        return hashlib.sha256(canonical).hexdigest()

    def _verify_files(self, entry: dict[str, Any]) -> None:
        restored = self._entry_path(entry)
        for relative, expected in entry.get("files", {}).items():
            _safe_component_path(relative)
            file_path = contained_path(self.root, str(restored / relative))
            original_path = restored / relative
            linked = any(part.is_symlink() or part.is_junction() for part in (original_path, *original_path.parents) if part != self.root and self.root in part.parents)
            if linked or not file_path.is_file() or _sha256(file_path) != expected:
                raise ValueError("回滚组件文件缺失或哈希不匹配")

    def _installed(self) -> dict[str, dict[str, Any]]:
        value = read_document(self.manifest_path)
        for name, entry in value.items():
            safe_identifier(name)
            if not isinstance(entry, dict) or entry.get("name") != name:
                raise ValueError("组件注册表名称与清单不一致")
            self._entry_path(entry)
        return value

    def _save(self, value: dict[str, Any], previous: dict[str, Any] | None = None) -> None:
        for entry in value.values():
            entry["path"] = self._entry_path(entry).relative_to(self.root).as_posix()
        normalized = {name: {**entry, "path": self._entry_path(entry).relative_to(self.root).as_posix()}
                      for name, entry in (previous or {}).items()}
        commit_document(self.root, value, normalized)

    def verify(self, name: str) -> dict[str, Any]:
        """校验已安装组件：逐个比对 ``component.json`` 里声明的文件哈希。

        纯只读——不修文件、不回滚、不改注册表。返回：

        ``{"name", "version", "ok", "checked", "problems": [...]}``

        ``problems`` 每项是 ``{"path", "reason"}``，reason 为
        ``missing`` / ``digest_mismatch`` / ``unsafe_path``。
        """
        import json

        safe_identifier(name)
        installed = self.list()
        entry = next((item for item in installed if item.get("name") == name), None)
        if entry is None:
            raise ValueError(f"组件未安装：{name}")

        version = str(entry["version"])
        manifest_file = contained_path(self.root, f".manifests/{name}/{version}.json")
        if not manifest_file.is_file():
            # 没有清单就无法校验——明确报出来，而不是假装通过。
            return {
                "name": name,
                "version": version,
                "ok": False,
                "checked": 0,
                "problems": [{"path": ".manifests", "reason": "missing_manifest"}],
            }

        try:
            raw = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "name": name,
                "version": version,
                "ok": False,
                "checked": 0,
                "problems": [{"path": ".manifests", "reason": f"unreadable: {exc}"}],
            }

        files = raw.get("files", {}) if isinstance(raw, dict) else {}
        if not isinstance(files, dict) or not files:
            return {
                "name": name,
                "version": version,
                "ok": False,
                "checked": 0,
                "problems": [{"path": ".manifests", "reason": "no_files_declared"}],
            }

        directory = self._entry_path(entry)
        problems: list[dict[str, str]] = []
        checked = 0
        for relative, expected in sorted(files.items()):
            try:
                # 复用同一套路径规范化：越界即失败，不尝试"修正"路径。
                target = contained_path(directory, str(relative))
            except (ValueError, OSError):
                problems.append({"path": str(relative), "reason": "unsafe_path"})
                continue
            if not target.is_file():
                problems.append({"path": str(relative), "reason": "missing"})
                continue
            actual = _sha256(target)
            checked += 1
            if str(expected).lower() != actual:
                problems.append({"path": str(relative), "reason": "digest_mismatch"})

        return {
            "name": name,
            "version": version,
            "ok": not problems,
            "checked": checked,
            "problems": problems,
        }

    def _entry_path(self, entry: dict[str, Any]) -> Path:
        safe_identifier(str(entry["name"]))
        safe_identifier(str(entry["version"]))
        expected = contained_path(self.root, f"{entry['name']}/{entry['version']}")
        actual = contained_path(self.root, str(entry["path"]))
        if actual != expected:
            raise ValueError("组件目录与名称版本不一致")
        return actual

    def _public_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        return {**entry, "path": str(self._entry_path(entry))}

def _stage_path(path: Path, *, directory: bool = False) -> os.stat_result | None:
    try:
        inspected = path.lstat()
    except FileNotFoundError:
        return None
    valid = stat.S_ISDIR if directory else stat.S_ISREG
    if not valid(inspected.st_mode) or getattr(inspected, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("组件暂存仅支持普通文件与目录")
    return inspected


def _scan_stage_prefix(stream: BinaryIO, size: int, chunk_size: int) -> Any:
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        block = stream.read(min(chunk_size, remaining))
        if not block:
            raise ValueError("组件暂存前缀与源文件不一致，未覆盖")
        digest.update(block)
        remaining -= len(block)
    return digest


def _require_stage_space(source: BinaryIO, folder: Path, offset: int) -> None:
    remaining = os.fstat(source.fileno()).st_size - offset
    if remaining < 0:
        raise ValueError("组件暂存前缀与源文件不一致，未覆盖")
    # This is only a preflight, not a reservation. Later write errors still surface.
    if remaining and shutil.disk_usage(folder).free < remaining:
        raise OSError("磁盘空间不足，无法继续暂存组件包")


def _append_stage(source: Path, partial: Path, expected: str, staged: os.stat_result | None,
                  chunk_size: int) -> None:
    offset = staged.st_size if staged is not None else 0
    with ExitStack() as stack:
        if staged is None:
            if not source.is_file():
                raise ValueError("组件暂存要求独立的本地源文件")
            reader = stack.enter_context(source.open("rb"))
            _require_stage_space(reader, partial.parent, 0)
            writer = stack.enter_context(partial.open("x+b"))
            digest = hashlib.sha256()
        else:
            writer = stack.enter_context(partial.open("r+b"))
            opened = os.fstat(writer.fileno())
            if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                    or not os.path.samestat(staged, opened) or opened.st_size != offset):
                raise ValueError("组件暂存文件已变化，未覆盖")
            digest = _scan_stage_prefix(writer, offset, chunk_size)
            prefix_sha = digest.hexdigest()
            current = os.fstat(writer.fileno())
            if current.st_size != offset or current.st_mtime_ns != opened.st_mtime_ns:
                raise ValueError("组件暂存文件已变化，未覆盖")
            if prefix_sha == expected:
                # A complete interrupted stage does not depend on its former source.
                os.fsync(writer.fileno())
                return
            if not source.is_file() or source.samefile(partial):
                raise ValueError("组件暂存要求独立的本地源文件")
            reader = stack.enter_context(source.open("rb"))
            if _scan_stage_prefix(reader, offset, chunk_size).hexdigest() != prefix_sha:
                raise ValueError("组件暂存前缀与源文件不一致，未覆盖")
            if os.fstat(writer.fileno()).st_mtime_ns != opened.st_mtime_ns:
                raise ValueError("组件暂存文件已变化，未覆盖")
            _require_stage_space(reader, partial.parent, offset)
        for block in iter(lambda: reader.read(chunk_size), b""):
            writer.write(block)
            digest.update(block)
        if digest.hexdigest() != expected:
            writer.truncate(offset)
            raise ValueError("组件暂存完成但SHA-256不匹配")
        writer.flush()
        os.fsync(writer.fileno())


def _publish_stage(partial: Path, completed: Path) -> None:
    # Same no-replace file primitives used by revision and Markdown delivery.
    if os.name == "nt":
        partial.rename(completed)
    else:
        os.link(partial, completed)
        partial.unlink()


def _safe_component_path(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts or "\\" in value or ":" in value:
        raise ValueError(f"不安全的组件路径: {value}")
    return path


def _verify_ed25519(public_key: bytes, payload: bytes, signature: str) -> None:
    """验证 ed25519 签名；失败必须给出**可读**原因。

    ⚠ 不能直接透传 ``cryptography.exceptions.InvalidSignature``：
    它的 ``str()`` 是**空串**，用户会看到一个空白错误提示，无从判断该做什么。
    仓库在 ``services/update_feed.py`` 里已处理过同一类问题，组件这条路径此前漏了。

    三类原因要能区分（用户据此决定找谁）：
    * 缺签名 / 签名不是合法 base64 ⇒ **包的问题**（重新取正确的包）；
    * 签名不匹配 ⇒ **包的问题**（可能被改过、或用错了密钥签）；
    * 信任根未配置 ⇒ **配置的问题**（由调用方负责，见 ``inspect_package``）。
    """
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise RuntimeError("验证组件签名需要cryptography") from exc

    if not str(signature or "").strip():
        raise ValueError("组件包缺少签名字段（signature）：该包未签名或清单不完整")
    try:
        raw_signature = base64.b64decode(signature, validate=True)
    except Exception as exc:  # noqa: BLE001 - 统一归为"签名格式无效"
        raise ValueError(f"组件签名不是合法的 base64：{exc}") from exc
    if len(raw_signature) != 64:
        raise ValueError(
            f"组件签名长度不对：ed25519 签名为 64 字节，实际 {len(raw_signature)} 字节"
        )
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(raw_signature, payload)
    except Exception as exc:  # noqa: BLE001 - InvalidSignature 的 str() 为空串
        raise ValueError(
            "组件签名校验失败：清单可能被改过，或不是用当前信任根对应的私钥签的"
        ) from exc


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _hash_zip_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> str:
    digest = hashlib.sha256()
    with archive.open(info) as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
