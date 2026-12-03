"""Shared bounded ZIP readers for signed offline packages and upgrades."""

from __future__ import annotations

import hashlib
import logging
import os
import stat
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

logger = logging.getLogger(__name__)


class UnsafePackageError(ValueError):
    """Raised when a package archive exceeds a verified local safety budget."""


@dataclass(frozen=True, slots=True)
class ZipReadLimits:
    max_entries: int = 100_000
    max_total_bytes: int = 20 * 1024**3
    max_file_bytes: int = 4 * 1024**3
    max_manifest_bytes: int = 16 * 1024**2
    max_compression_ratio: float = 200.0


DEFAULT_ZIP_READ_LIMITS = ZipReadLimits()


def validate_zip_archive(
    archive: zipfile.ZipFile,
    *,
    required: tuple[str, ...] = (),
    limits: ZipReadLimits = DEFAULT_ZIP_READ_LIMITS,
) -> dict[str, zipfile.ZipInfo]:
    """Validate archive metadata before any member body is read into memory."""
    infos = archive.infolist()
    if len(infos) > limits.max_entries:
        raise UnsafePackageError(f"package contains more than {limits.max_entries} entries")
    members: dict[str, zipfile.ZipInfo] = {}
    total = 0
    seen: set[str] = set()
    for info in infos:
        relative = _safe_relative(info.filename)
        name = relative.as_posix()
        key = name.casefold()
        if key in seen:
            raise UnsafePackageError(f"package contains a duplicate path: {info.filename!r}")
        seen.add(key)
        if info.flag_bits & 0x1:
            raise UnsafePackageError(f"encrypted package members are not supported: {info.filename!r}")
        unix_mode = (info.external_attr >> 16) & 0xFFFF
        if stat.S_ISLNK(unix_mode):
            raise UnsafePackageError(f"package links are not supported: {info.filename!r}")
        if info.is_dir():
            members[name] = info
            continue
        if info.file_size < 0 or info.file_size > limits.max_file_bytes:
            raise UnsafePackageError(f"package member is too large: {info.filename!r}")
        total += info.file_size
        if total > limits.max_total_bytes:
            raise UnsafePackageError("package exceeds the total uncompressed size limit")
        if info.file_size and info.compress_size <= 0:
            raise UnsafePackageError(f"package member has invalid compressed size: {info.filename!r}")
        # S4.5 P3#146：压缩比检查仅对足够大的成员生效（小文本文件高压缩比正常，不再误伤）
        if (
            info.compress_size
            and info.file_size >= 16 * 1024
            and info.file_size / info.compress_size > limits.max_compression_ratio
        ):
            raise UnsafePackageError(f"package member has suspicious compression ratio: {info.filename!r}")
        members[name] = info
    missing = [name for name in required if name not in members or members[name].is_dir()]
    if missing:
        raise UnsafePackageError(f"package is missing required members: {', '.join(missing)}")
    return members


def read_zip_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    maximum_bytes: int,
) -> bytes:
    """Read a small validated member while enforcing a second size bound."""
    if info.file_size > maximum_bytes:
        raise UnsafePackageError(f"package metadata member exceeds {maximum_bytes} bytes: {info.filename!r}")
    with archive.open(info) as stream:
        payload = stream.read(maximum_bytes + 1)
    if len(payload) != info.file_size or len(payload) > maximum_bytes:
        raise UnsafePackageError(f"package member size mismatch: {info.filename!r}")
    return payload


def zip_member_mode(info: zipfile.ZipInfo) -> int | None:
    """从 zip 成员的 ``external_attr`` 取 POSIX 权限位；没有记录 ⇒ ``None``。

    ★★ 为什么必须有这条往返（2026-09-30 发现的缺陷）：zip 把 ``st_mode`` 放在
    ``external_attr`` 的高 16 位，而客户端此前**完全没读它**，一律用"新建文件的默认模式"写出
    （``shutil.copy2`` 只保留**源**文件模式，而源是刚解出来的临时文件）。后果是
    **Linux/macOS 上经变更包或整包替换后的 ``omnicrawler`` 变成不可执行** —— 应用直接起不来。
    Windows 上这个位没有意义（``os.chmod`` 只切只读），所以此前一直没暴露。

    安全钳制（包是**不可信容器**：变更包本身不签名，只有成员哈希来自已签名清单）：
    ``mode & 0o777`` —— 只保留 rwx，**丢掉 setuid/setgid/sticky**。
    否则一个被投毒的包就能给落下来的文件设特权位。
    """
    raw = (info.external_attr >> 16) & 0xFFFF
    mode = raw & 0o777
    if not mode:
        # 0 表示"没记录"（很多工具产出的 zip 就是这样）：**什么都不做**，
        # 保持当前默认行为，免得把本来正常的包改坏。
        return None
    return mode


def apply_zip_member_mode(info: zipfile.ZipInfo, path: Path) -> int | None:
    """把成员记录的权限位落到文件上（Windows 上无害：只影响只读位）。"""
    mode = zip_member_mode(info)
    if mode is None:
        return None
    try:
        path.chmod(mode)
    except OSError:
        # chmod 失败不阻断落地：内容哈希才是安全判据，权限位是正确性优化。
        # 但也不能静默 —— 权限位丢了正是"应用起不来"那类故障。
        logger.warning("无法设置文件权限位 %o: %s", mode, path)
        return None
    return mode


def copy_zip_member(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    destination: Path,
) -> str:
    """Stream one validated member to disk and return its SHA-256 digest.

    Writes to a temporary sibling and atomically renames on success, so a
    failed or oversized extraction never leaves a partial file behind.

    权限位（``external_attr``）在**改名之前**落到临时文件上，随后的 ``os.replace``
    把这个模式一并带过去 —— 于是"改权限"与"落地"仍然是**一次原子替换**。
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_name = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    digest = hashlib.sha256()
    written = 0
    try:
        with archive.open(info) as source, temp_name.open("xb") as target:
            while chunk := source.read(1024 * 1024):
                written += len(chunk)
                if written > info.file_size:
                    raise UnsafePackageError(f"package member expanded beyond metadata: {info.filename!r}")
                digest.update(chunk)
                target.write(chunk)
        if written != info.file_size:
            raise UnsafePackageError(f"package member size mismatch: {info.filename!r}")
        apply_zip_member_mode(info, temp_name)
        os.replace(temp_name, destination)
    except Exception:
        temp_name.unlink(missing_ok=True)
        raise
    return digest.hexdigest()




# ── tar 归档（Linux 便携包是 `.tar.xz`，不是 zip）────────────────────────
#
# ★★ 2026-12-04（实测）：`services/updater.apply_archive()` 此前**只认 zipfile**，
#   而 Linux 的主产物是 `.tar.xz`（`build_linux.sh` 只产它、不产 zip）。
#   后果：Linux 用户一旦走到「全量兜底」（跨大版本，或本版没产变更包）就拿到
#   `BadZipFile: File is not a zip file` —— 而 v1.2.6 恰好没有变更包，
#   所以「1.2.6 → 1.2.7」这一步在 Linux 上是必然踩到的。
#
#   这类"容器格式"差异不应该让上层各写一遍校验逻辑：路径安全、体积上限、
#   压缩比、符号链接拒绝这些判据与 zip 完全同源，所以在这里做同一套。


@dataclass(frozen=True, slots=True)
class TarMember:
    """tar 成员的**已校验**元数据（与 `zipfile.ZipInfo` 的用法对齐，便于上层共用落盘逻辑）。"""

    name: str
    size: int
    mode: int | None
    is_dir: bool
    _handle: object = None  # tarfile.TarInfo；只用于取内容，不在外部解引用


def validate_tar_archive(
    archive: tarfile.TarFile,
    *,
    required: tuple[str, ...] = (),
    limits: ZipReadLimits = DEFAULT_ZIP_READ_LIMITS,
) -> dict[str, TarMember]:
    """tar 版本的 `validate_zip_archive`：**同一套**判据、同一组上限。

    判据与 zip 侧逐条对应：条目数、单文件体积、总体积、重复路径、符号链接/硬链接、
    路径安全（绝对路径 / `..` / 盘符冒号）。

    ★ tar 侧额外需要查的：`tarfile` 支持**硬链接与设备文件**，zip 侧没有对应概念。
    它们和符号链接一样属于"包不该携带的东西"，一律拒绝。
    """
    members: dict[str, TarMember] = {}
    seen: set[str] = set()
    total = 0
    count = 0
    for info in archive.getmembers():
        count += 1
        if count > limits.max_entries:
            raise UnsafePackageError(f"package contains more than {limits.max_entries} entries")
        relative = _safe_relative(info.name)
        name = relative.as_posix()
        key = name.casefold()
        if key in seen:
            raise UnsafePackageError(f"package contains a duplicate path: {info.name!r}")
        seen.add(key)
        if info.issym() or info.islnk():
            raise UnsafePackageError(f"package links are not supported: {info.name!r}")
        if not (info.isdir() or info.isfile()):
            raise UnsafePackageError(f"package member is not a regular file: {info.name!r}")
        if info.isdir():
            members[name] = TarMember(name=name, size=0, mode=None, is_dir=True, _handle=info)
            continue
        if info.size < 0 or info.size > limits.max_file_bytes:
            raise UnsafePackageError(f"package member is too large: {info.name!r}")
        total += info.size
        if total > limits.max_total_bytes:
            raise UnsafePackageError("package exceeds the total uncompressed size limit")
        members[name] = TarMember(
            name=name,
            size=info.size,
            mode=(info.mode & 0o777) or None,
            is_dir=False,
            _handle=info,
        )
    missing = [name for name in required if name not in members or members[name].is_dir]
    if missing:
        raise UnsafePackageError(f"package is missing required members: {', '.join(missing)}")
    return members


def copy_tar_member(
    archive: tarfile.TarFile,
    member: TarMember,
    destination: Path,
) -> str:
    """Stream one validated tar member to disk and return its SHA-256 digest.

    与 `copy_zip_member` 同构：写临时同目录文件 → 落权限位 → 原子改名。
    """
    if member.is_dir:
        destination.mkdir(parents=True, exist_ok=True)
        return ""
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_name = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    digest = hashlib.sha256()
    written = 0
    try:
        source = archive.extractfile(member._handle)  # type: ignore[arg-type]
        if source is None:
            raise UnsafePackageError(f"package member could not be read: {member.name!r}")
        with source, temp_name.open("xb") as target:
            while chunk := source.read(1024 * 1024):
                written += len(chunk)
                if written > member.size:
                    raise UnsafePackageError(
                        f"package member expanded beyond metadata: {member.name!r}"
                    )
                digest.update(chunk)
                target.write(chunk)
        if written != member.size:
            raise UnsafePackageError(f"package member size mismatch: {member.name!r}")
        if member.mode is not None:
            try:
                temp_name.chmod(member.mode)
            except OSError:
                logger.warning("无法设置文件权限位 %o: %s", member.mode, temp_name)
        os.replace(temp_name, destination)
    except Exception:
        temp_name.unlink(missing_ok=True)
        raise
    return digest.hexdigest()


def open_tar_archive(path: Path) -> tarfile.TarFile:
    """按扩展名以**对应压缩模式**打开 tar（`.tar.xz` → `r:xz`）。

    不用 `r:*` 自动探测：只接受本仓实际发布的这几种压缩，探测型模式会把
    「本该拒绝的陌生容器」也尝试解析一遍。
    """
    name = path.name.lower()
    if name.endswith(".tar.xz"):
        return tarfile.open(path, mode="r:xz")
    if name.endswith(".tar.gz") or name.endswith(".tgz"):
        return tarfile.open(path, mode="r:gz")
    if name.endswith(".tar"):
        return tarfile.open(path, mode="r:")
    raise UnsafePackageError(f"不支持的 tar 扩展名: {path.name!r}")

def _safe_relative(name: str) -> PurePosixPath:
    normalized = name.replace("\\", "/")
    path = PurePosixPath(normalized)
    if (
        not normalized
        or not path.parts
        or path.is_absolute()
        or ".." in path.parts
        # ★ 2026-12-02 修：判据从「**第一段**带冒号」收紧到「**任意段**带冒号」。
        #
        #   只查第一段会漏 ``a/b:c``：它通过了这里，返回的是 ``PurePosixPath``，
        #   而调用方用 ``Path(*relative.parts)`` 拼落地路径 —— 在 Windows 上
        #   ``Path("a", "b:c")`` 把 ``b:`` 当**盘符**，解析成 ``b:c``，
        #   **已不在目标目录下**（``(dest / rel).resolve()`` 实测为 ``b:c``）。
        #   冒号在 Windows 文件名里本就非法，归档成员也不该用它；整段拒绝。
        or any(":" in part for part in path.parts)
    ):
        raise UnsafePackageError(f"unsafe package path: {name!r}")
    return path
