"""Local market-install ownership evidence; independent from installers and network clients."""
from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .component_recipe import recipe_directory_name
from .component_registry import read_document, registry_lock, safe_identifier


class RecipeInstallError(RuntimeError):
    """recipe 安装失败（下载、校验或装配任一阶段）。"""


_OWNER = ".omnicrawler-market-owner"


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
    if (info.get("schema") != 1 or info.get("receipt_id") != token
            or not re.fullmatch(r"[0-9a-f]{64}", str(info.get("recipe_digest", "")))):
        return None
    component_id = safe_identifier(str(info.get("id", "")))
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
