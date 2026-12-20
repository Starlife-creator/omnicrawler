"""Local market-install ownership evidence; independent from installers and network clients."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .component_recipe import (
    RecipeError,
    current_abi,
    current_architecture,
    current_platform,
    recipe_directory_name,
)
from .component_registry import read_document, registry_lock, safe_identifier


class RecipeInstallError(RuntimeError):
    """recipe 安装失败（下载、校验或装配任一阶段）。"""


_OWNER = ".omnicrawler-market-owner"
ARTICLE_WHEEL_LOCK_FIELD = "article_wheel_lock_v1_sha256"
MAX_ARTICLE_WHEEL_BYTES = 64 * 1024**2


def article_wheel_lock_sha256(recipe_digest: str, artifacts: list[dict[str, Any]]) -> str:
    """Fingerprint one exact selected archive set; this never grants use of it."""
    wheels: list[tuple[str, int]] = []
    for artifact in artifacts:
        digest, size = artifact.get("sha256"), artifact.get("size")
        if (
            not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or type(size) is not int
            or not 0 < size <= MAX_ARTICLE_WHEEL_BYTES
            or artifact.get("format") != "whl"
            or artifact.get("extract_to") != "site-packages"
            or str(artifact.get("source") or "remote").lower() != "remote"
        ):
            raise RecipeError("正文组件的项目依赖锁需要明确且有界的原始 wheel 摘要和大小")
        wheels.append((digest, size))
    if not wheels or len({digest for digest, _ in wheels}) != len(wheels):
        raise RecipeError("正文组件的项目依赖锁没有唯一的原始 wheel 集合")
    payload = (
        "omnicrawler.extract-article-wheel-lock/v1",
        recipe_digest,
        current_platform(),
        current_architecture(),
        current_abi(),
        sorted(wheels),
    )
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode("utf-8")).hexdigest()


def _linked(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def _market_paths(component_root: str | Path) -> tuple[Path, Path]:
    root = Path(component_root).absolute()
    store = root / ".market-installs"
    if _linked(root) or _linked(store) or _linked(store / ".registry.lock"):
        raise RecipeInstallError("组件管理目录不能是符号链接或目录联接")
    root = root.resolve()
    return root, root / store.name


def _require_absent(path: Path) -> None:
    if _linked(path) or path.exists():
        raise RecipeInstallError(f"目录或文件已存在，不会覆盖或接管：{path}")


def _revocation_path(store: Path, component_id: str, version: str) -> Path:
    key = hashlib.sha256(f"{component_id}\0{version}".encode()).hexdigest()
    return store / f"revoked-{key[:32]}.json"


def _revocation_info(root: Path, store: Path, component_id: str, version: str) -> dict[str, Any] | None:
    """Read a persistent id+version revocation; corrupt markers fail closed."""
    marker = _revocation_path(store, component_id, version)
    if _linked(marker):
        raise RecipeInstallError("组件撤销标记不能是符号链接或目录联接")
    if not marker.exists():
        return None
    if not marker.is_file() or marker.stat().st_size > 64 * 1024:
        raise RecipeInstallError("组件撤销标记无效，按已撤销处理")
    try:
        data = read_document(marker)
    except (OSError, ValueError) as exc:
        raise RecipeInstallError("组件撤销标记损坏，按已撤销处理") from exc
    if (
        not isinstance(data, dict)
        or data.get("id") != component_id
        or data.get("version") != version
        or not str(data.get("reason", "")).strip()
    ):
        raise RecipeInstallError("组件撤销标记与安装身份不一致，按已撤销处理")
    return data


def revoke_catalog_installation(
    component_root: str | Path,
    receipt_id: str,
    expected_digest: str,
    *,
    reason: str,
    actor: str = "local-user",
) -> dict[str, Any]:
    """Persist an id+version revocation across uninstall/reinstall and restart."""
    if not reason.strip() or not actor.strip():
        raise RecipeInstallError("撤销需要明确理由与操作者")
    root, store = _market_paths(component_root)
    with registry_lock(store):
        info = _installed_receipt(root, store, receipt_id)
        if not info or info.get("recipe_digest") != expected_digest:
            raise RecipeInstallError("组件安装凭据已变化，未撤销；请刷新列表")
        existing = _revocation_info(root, store, str(info["id"]), str(info["version"]))
        if existing is not None:
            return {"status": "already_revoked", **existing}
        marker = _revocation_path(store, str(info["id"]), str(info["version"]))
        payload = {
            "id": info["id"],
            "version": info["version"],
            "recipe_digest": expected_digest,
            "reason": reason.strip(),
            "actor": actor.strip(),
            "revoked_at": __import__("datetime")
            .datetime.now(__import__("datetime").timezone.utc)
            .isoformat(timespec="seconds"),
        }
        store.mkdir(exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=store, prefix=".revoked-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, sort_keys=True)
            os.replace(temp, marker)
        except BaseException:
            try:
                os.unlink(temp)
            except FileNotFoundError:
                pass
            raise
        return {"status": "revoked", **payload}


def _shared_tree(root: Path, store: Path, info: dict[str, Any]) -> Path | None:
    """Resolve a schema3 project receipt through its pinned shared store."""
    pointer = store / "shared-store.json"
    if _linked(pointer) or not pointer.is_file() or pointer.stat().st_size > 4096:
        return None
    try:
        ref = read_document(pointer)
        if ref.get("schema") != 1 or ref.get("store_id") != info.get("store_id"):
            return None
        from .component_shared_store import open_component_store, verify_assembly

        shared = open_component_store(Path(str(ref.get("root", ""))))
        if shared.store_id != ref.get("store_id"):
            return None
        key = str(info.get("assembly_key", ""))
        tree = verify_assembly(shared, key)
        if tree is None:
            return None
        manifest = read_document(shared.root / "assemblies" / key / "manifest.json")
        if manifest.get("tree_sha256") != info.get("tree_sha256"):
            return None
        return tree
    except (OSError, ValueError, TypeError):
        return None


def _installed_receipt(root: Path, store: Path, token: str) -> dict[str, Any] | None:
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        return None
    record = store / f"{token}.json"
    if _linked(record) or not record.is_file() or record.stat().st_size > 64 * 1024:
        return None
    info = read_document(record)
    schema = info.get("schema")
    if (
        type(schema) is not int
        or schema not in {1, 2, 3}
        or info.get("receipt_id") != token
        or not re.fullmatch(r"[0-9a-f]{64}", str(info.get("recipe_digest", "")))
    ):
        return None
    component_id = safe_identifier(str(info.get("id", "")))
    if schema == 2 or (schema == 3 and component_id == "extract-article"):
        lock = info.get(ARTICLE_WHEEL_LOCK_FIELD)
        if (
            component_id != "extract-article"
            or not isinstance(lock, str)
            or not re.fullmatch(r"[0-9a-f]{64}", lock)
        ):
            return None
    elif ARTICLE_WHEEL_LOCK_FIELD in info:
        return None  # Do not confuse a damaged new record with a legacy record.
    version = safe_identifier(str(info.get("version", "")))
    if schema == 3:
        target = _shared_tree(root, store, info)
        if target is None:
            return None
    else:
        target = root / recipe_directory_name(component_id, version)
        marker = target / _OWNER
        if (
            _linked(target)
            or not target.is_dir()
            or _linked(marker)
            or not marker.is_file()
            or marker.stat().st_size != len(token)
            or marker.read_bytes() != token.encode("ascii")
        ):
            return None
    revoked = _revocation_info(root, store, component_id, version)
    if revoked is not None:
        return {
            **info,
            "path": str(target),
            "revoked": True,
            "revocation_reason": str(revoked.get("reason", "")),
        }
    return {**info, "path": str(target)}


def list_catalog_installs(component_root: str | Path) -> list[dict[str, Any]]:
    """Only enumerate host receipts, never infer ownership from a directory/manifest."""
    root, store = _market_paths(component_root)
    if not store.is_dir():
        return []
    result = []
    for record in sorted(store.glob("*.json")):
        try:
            info = _installed_receipt(root, store, record.stem)
        except (OSError, ValueError, RecipeInstallError):
            continue  # A stale/corrupt receipt or marker is isolated from healthy installs.
        if info is not None:
            result.append(info)
    return result


@contextmanager
def leased_catalog_receipt(component_root: Path, expected: dict[str, Any]) -> Iterator[Path]:
    """Pin the reviewed installation while a consumer copies its required local bytes."""
    root, store = _market_paths(component_root)
    token = expected.get("receipt_id")
    if not isinstance(token, str) or not store.is_dir():
        raise RecipeInstallError("未找到已选市场组件的安装凭据")
    with registry_lock(store):
        observed = _installed_receipt(root, store, token)
        if observed is None:
            raise RecipeInstallError("已选市场组件的安装凭据已变，请刷新")
        if observed.get("revoked") is True:
            raise RecipeInstallError("已选市场组件已被撤销，不再授予新的使用引用")
        if observed != expected:
            raise RecipeInstallError("已选市场组件的安装凭据已变，请刷新")
        if observed.get("schema") != 3:
            yield Path(observed["path"])
            return
        shared_info = observed
    pointer = read_document(store / "shared-store.json")
    from .component_shared_store import lease_assembly, open_component_store, verify_assembly

    shared = open_component_store(Path(str(pointer.get("root", ""))))
    key = str(shared_info.get("assembly_key", ""))
    if shared.store_id != shared_info.get("store_id") or verify_assembly(shared, key) is None:
        raise RecipeInstallError("共享组件装配已丢失或摘要不符")
    with lease_assembly(shared, root, shared_info):
        yield Path(shared_info["path"])
