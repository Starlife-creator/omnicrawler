"""Local market-install ownership evidence; independent from installers and network clients."""
from __future__ import annotations

import hashlib
import json
import re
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
        if (not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(size) is not int or not 0 < size <= MAX_ARTICLE_WHEEL_BYTES
                or artifact.get("format") != "whl" or artifact.get("extract_to") != "site-packages"
                or str(artifact.get("source") or "remote").lower() != "remote"):
            raise RecipeError("正文组件的项目依赖锁需要明确且有界的原始 wheel 摘要和大小")
        wheels.append((digest, size))
    if not wheels or len({digest for digest, _ in wheels}) != len(wheels):
        raise RecipeError("正文组件的项目依赖锁没有唯一的原始 wheel 集合")
    payload = ("omnicrawler.extract-article-wheel-lock/v1", recipe_digest,
               current_platform(), current_architecture(), current_abi(), sorted(wheels))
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


def _installed_receipt(root: Path, store: Path, token: str) -> dict[str, Any] | None:
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        return None
    record = store / f"{token}.json"
    if _linked(record) or not record.is_file() or record.stat().st_size > 64 * 1024:
        return None
    info = read_document(record)
    schema = info.get("schema")
    if (type(schema) is not int or schema not in {1, 2} or info.get("receipt_id") != token
            or not re.fullmatch(r"[0-9a-f]{64}", str(info.get("recipe_digest", "")))):
        return None
    component_id = safe_identifier(str(info.get("id", "")))
    if schema == 2:
        lock = info.get(ARTICLE_WHEEL_LOCK_FIELD)
        if (component_id != "extract-article" or not isinstance(lock, str)
                or not re.fullmatch(r"[0-9a-f]{64}", lock)):
            return None
    elif ARTICLE_WHEEL_LOCK_FIELD in info:
        return None  # Do not confuse a damaged new record with a legacy record.
    version = safe_identifier(str(info.get("version", "")))
    target = root / recipe_directory_name(component_id, version)
    marker = target / _OWNER
    if (_linked(target) or not target.is_dir() or _linked(marker) or not marker.is_file()
            or marker.stat().st_size != len(token) or marker.read_bytes() != token.encode("ascii")):
        return None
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
        except (OSError, ValueError):
            continue  # A stale or corrupt receipt cannot authorize a mutation.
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
        if observed is None or observed != expected:
            raise RecipeInstallError("已选市场组件的安装凭据已变，请刷新")
        yield Path(observed["path"])
