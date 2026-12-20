"""K56 first slice: content-keyed shared assemblies, project refs, leases and strict GC."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..core.runtime_paths import portable_data_root
from .component_recipe import current_abi, current_architecture, current_platform, recipe_digest
from .component_registry import read_document, registry_lock


class SharedBlobDiskSpaceError(OSError):
    """Low disk for one shared blob; the numbers are the actual preflight arithmetic."""

    def __init__(self, *, needed_bytes: int, free_bytes: int) -> None:
        self.needed_bytes = int(needed_bytes)
        self.free_bytes = int(free_bytes)
        self.missing_bytes = max(0, self.needed_bytes - self.free_bytes)
        super().__init__(
            errno.ENOSPC,
            f"共享 blob 可用磁盘空间不足：还需 {self.needed_bytes} 字节，可用 {self.free_bytes} 字节，"
            f"缺少 {self.missing_bytes} 字节",
        )


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def default_component_store_root() -> Path:
    return portable_data_root() / ".omnicrawler" / "component-store"


@dataclass(frozen=True)
class ComponentStore:
    root: Path
    store_id: str


def _atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".shared-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


def open_component_store(root: str | Path | None = None, *, create: bool = False) -> ComponentStore:
    target = Path(root) if root is not None else default_component_store_root()
    target = target.absolute()
    if _linked(target):
        raise ValueError("共享组件存储根不能是链接")
    if create:
        target.mkdir(parents=True, exist_ok=True)
    marker = target / "store.json"
    if not marker.is_file() or _linked(marker):
        raise ValueError("共享组件存储未初始化")
    info = read_document(marker)
    store_id = info.get("store_id") if isinstance(info, dict) else None
    if (
        type(info.get("schema")) is not int
        or info.get("schema") != 1
        or not isinstance(store_id, str)
        or len(store_id) != 32
    ):
        raise ValueError("共享组件存储标识无效")
    if create and not marker.exists():
        pass
    return ComponentStore(target.resolve(), store_id)


def create_component_store(root: str | Path | None = None) -> ComponentStore:
    target = Path(root) if root is not None else default_component_store_root()
    target = target.absolute()
    if _linked(target):
        raise ValueError("共享组件存储根不能是链接")
    target.mkdir(parents=True, exist_ok=True)
    marker = target / "store.json"
    if _linked(marker):
        raise ValueError("共享组件存储标识不能是链接")
    if not marker.exists():
        descriptor, temporary = tempfile.mkstemp(dir=target, prefix=".store-", suffix=".tmp")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump({"schema": 1, "store_id": uuid.uuid4().hex}, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, marker)  # atomic exclusive publish; readers never see a partial marker
            except FileExistsError:
                pass
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    return open_component_store(target)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def component_assembly_key(recipe: dict[str, Any], *, catalog_id: str | None = None) -> str:
    artifacts = []
    for item in recipe.get("artifacts") or []:
        artifacts.append(
            {
                key: item.get(key)
                for key in (
                    "sha256",
                    "size",
                    "format",
                    "extract_to",
                    "include",
                    "strip_components",
                    "filename",
                    "source",
                )
            }
        )
    inputs = {
        "generator": "omnicrawler.component-assembly/v2",
        "recipe_digest": recipe_digest(recipe),
        "id": recipe.get("id") or catalog_id,
        "name": recipe.get("name"),
        "version": recipe.get("version"),
        "kind": recipe.get("kind"),
        "entry": recipe.get("entry"),
        "platform": current_platform(),
        "architecture": current_architecture(),
        "abi": current_abi(),
        "preserve_article_wheels": catalog_id == "extract-article",
        "artifacts": artifacts,
    }
    return hashlib.sha256(canonical_json(inputs).encode("utf-8")).hexdigest()


def tree_digest(tree: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(tree.rglob("*")):
        if _linked(path):
            raise ValueError("共享装配树不能含链接")
        if not path.is_file():
            continue
        digest.update(path.relative_to(tree).as_posix().encode("utf-8") + b"\0")
        digest.update(str(path.stat().st_size).encode("ascii") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def verify_assembly(store: ComponentStore, assembly_key: str) -> Path | None:
    if not isinstance(assembly_key, str) or not re.fullmatch(r"[0-9a-f]{64}", assembly_key):
        return None
    base = store.root / "assemblies" / assembly_key
    manifest_path, tree = base / "manifest.json", base / "tree"
    if (
        _linked(base)
        or _linked(tree)
        or _linked(manifest_path)
        or not manifest_path.is_file()
        or not tree.is_dir()
    ):
        return None
    try:
        manifest = read_document(manifest_path)
        if (
            manifest.get("schema") != 1
            or manifest.get("store_id") != store.store_id
            or manifest.get("assembly_key") != assembly_key
        ):
            return None
        if manifest.get("tree_sha256") != tree_digest(tree):
            return None
    except (OSError, ValueError, TypeError):
        return None
    return tree


def _project_key(project_root: Path) -> str:
    return hashlib.sha256(os.path.normcase(str(project_root.resolve())).encode("utf-8")).hexdigest()[:32]


def bind_reference(store: ComponentStore, project_root: str | Path, receipt: dict[str, Any]) -> None:
    root = Path(project_root).resolve()
    token = str(receipt.get("receipt_id", ""))
    key = str(receipt.get("assembly_key", ""))
    if verify_assembly(store, key) is None:
        raise ValueError("共享装配缺失或摘要不符")
    with registry_lock(store.root):
        ref = {
            "schema": 1,
            "store_id": store.store_id,
            "project_key": _project_key(root),
            "project_root": str(root),
            "receipt_id": token,
            "id": receipt.get("id"),
            "version": receipt.get("version"),
            "recipe_digest": receipt.get("recipe_digest"),
            "assembly_key": key,
        }
        _atomic(store.root / "refs" / _project_key(root) / f"{token}.json", ref)


def release_reference(store: ComponentStore, project_root: str | Path, receipt_id: str) -> bool:
    path = store.root / "refs" / _project_key(Path(project_root)) / f"{receipt_id}.json"
    with registry_lock(store.root):
        if path.is_file():
            path.unlink()
            return True
        return False


def _read_json_checked(store: ComponentStore, path: Path) -> dict[str, Any]:
    if _linked(path) or not path.is_file():
        raise ValueError("共享引用或租约不可读")
    data = read_document(path)
    if (
        data.get("schema") != 1
        or data.get("store_id") != store.store_id
        or not isinstance(data.get("assembly_key"), str)
    ):
        raise ValueError("共享引用或租约无效")
    return data


def collect_garbage(store: ComponentStore, *, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(UTC)
    with registry_lock(store.root):
        live: set[str] = set()
        for path in sorted((store.root / "refs").rglob("*.json")):
            data = _read_json_checked(store, path)
            live.add(data["assembly_key"])
        leases_dir = store.root / "leases"
        for path in sorted(leases_dir.glob("*.json")):
            data = _read_json_checked(store, path)
            expires = data.get("expires_at")
            if not isinstance(expires, str):
                raise ValueError("共享租约缺少到期时间")
            if datetime.fromisoformat(expires).astimezone(UTC) <= now:
                path.unlink()
                continue
            live.add(data["assembly_key"])
        assemblies = store.root / "assemblies"
        removed = 0
        for base in list(assemblies.iterdir()) if assemblies.is_dir() else []:
            if not base.is_dir() or _linked(base):
                raise ValueError("共享装配目录无效")
            if base.name in live:
                continue
            trash = store.root / "trash" / uuid.uuid4().hex
            trash.parent.mkdir(exist_ok=True)
            base.rename(trash)
            shutil.rmtree(trash, ignore_errors=True)
            removed += 1
        return {"removed_assemblies": removed}


@contextmanager
def lease_assembly(
    store: ComponentStore, project_root: str | Path, receipt: dict[str, Any], *, ttl_seconds: int = 600
) -> Iterator[Path]:
    key = str(receipt.get("assembly_key", ""))
    lease_id = uuid.uuid4().hex
    payload = {
        "schema": 1,
        "store_id": store.store_id,
        "lease_id": lease_id,
        "receipt_id": receipt.get("receipt_id"),
        "project_key": _project_key(Path(project_root)),
        "assembly_key": key,
        "expires_at": datetime.fromtimestamp(datetime.now(UTC).timestamp() + ttl_seconds, UTC).isoformat(),
    }
    with registry_lock(store.root):
        tree = verify_assembly(store, key)
        if tree is None:
            raise ValueError("共享装配缺失或摘要不符")
        _atomic(store.root / "leases" / f"{lease_id}.json", payload)
    try:
        yield tree
    finally:
        with registry_lock(store.root):
            lease = store.root / "leases" / f"{lease_id}.json"
            if lease.exists():
                lease.unlink()
        collect_garbage(store)


def pending_lease_payload(
    store: ComponentStore, assembly_key: str, *, ttl_seconds: int = 600
) -> tuple[str, dict[str, Any]]:
    """Lease protecting a just-published assembly until its first project ref exists."""
    lease_id = uuid.uuid4().hex
    payload = {
        "schema": 1,
        "store_id": store.store_id,
        "lease_id": lease_id,
        "assembly_key": assembly_key,
        "pending": True,
        "expires_at": datetime.fromtimestamp(datetime.now(UTC).timestamp() + ttl_seconds, UTC).isoformat(),
    }
    return lease_id, payload


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ensure_shared_blob_unlocked(
    store: ComponentStore, artifact: dict[str, Any], *, opener: Any, url: str | None = None
) -> Path:
    """Fetch one artifact into blobs/sha256, resuming an owned partial by Range."""
    expected = str(artifact.get("sha256", ""))
    size = artifact.get("size")
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or type(size) is not int or size <= 0:
        raise ValueError("共享 blob 缺少有效摘要或大小")
    blob = store.root / "blobs" / "sha256" / expected

    def _valid(path: Path) -> bool:
        return path.is_file() and path.stat().st_size == size and _sha256_file(path) == expected

    if _valid(blob):
        return blob
    blob.parent.mkdir(parents=True, exist_ok=True)
    if blob.exists() or _linked(blob):
        try:
            blob.unlink()
        except OSError:
            pass
    partial_dir = store.root / "partials"
    partial_dir.mkdir(exist_ok=True)
    partial = partial_dir / f"{expected}.part"
    if _linked(partial):
        raise ValueError("共享 blob 断点文件不能是链接")
    if partial.exists():
        if partial.stat().st_size == size and _valid(partial):
            partial.replace(blob)
            return blob
        if partial.stat().st_size >= size:
            partial.unlink()
    for _attempt in range(2):
        have = partial.stat().st_size if partial.is_file() else 0
        needed = max(0, size - have)
        free = shutil.disk_usage(partial_dir).free
        if free < needed:
            raise SharedBlobDiskSpaceError(needed_bytes=needed, free_bytes=free)
        headers = {"Range": f"bytes={have}-"} if have else None
        try:
            with opener(str(url or artifact.get("url") or ""), headers=headers) as response:
                status = getattr(response, "status", None) or getattr(response, "code", 200)
                if have and status == 206:
                    content_range = str(getattr(response, "headers", {}).get("Content-Range", ""))
                    if content_range and not content_range.startswith(f"bytes {have}-"):
                        raise ValueError("共享 blob Range 响应起点不匹配")
                if have and status != 206:
                    have = 0
                with partial.open("ab" if have else "wb") as out:
                    while chunk := response.read(1024 * 1024):
                        remaining = size - out.tell()
                        if remaining <= 0:
                            break
                        out.write(chunk[:remaining])
                        if len(chunk) > remaining:
                            break
        except Exception as exc:
            if getattr(exc, "code", None) == 416 and have:
                partial.unlink(missing_ok=True)
                continue
            raise
        if _valid(partial):
            partial.replace(blob)
            return blob
        if partial.exists():
            partial.unlink()  # bad complete/overlong partial: retry once from scratch
    raise ValueError("共享 blob 摘要不符，已丢弃坏断点")


def ensure_shared_blob(
    store: ComponentStore, artifact: dict[str, Any], *, opener: Any, url: str | None = None
) -> Path:
    """Serialize every writer for one content digest, across differing assemblies."""
    expected = str(artifact.get("sha256", ""))
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("共享 blob 缺少有效摘要")
    lock_root = store.root / "locks" / f"blob-{expected}"
    lock_root.mkdir(parents=True, exist_ok=True)
    with registry_lock(lock_root):
        return _ensure_shared_blob_unlocked(store, artifact, opener=opener, url=url)
