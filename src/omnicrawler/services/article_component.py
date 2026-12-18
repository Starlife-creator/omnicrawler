"""Resolve one published article component from this project; never execute its editable install tree."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
from pathlib import Path
from typing import Any

from ..core.runtime_paths import application_dir, bundle_root
from .article_operation import MAX_HTML, MAX_TEXT, OPERATION
from .component_market_inventory import local_market_components, market_receipts, matches_catalog
from .component_market_receipts import (
    ARTICLE_WHEEL_LOCK_FIELD,
    MAX_ARTICLE_WHEEL_BYTES,
    RecipeInstallError,
    article_wheel_lock_sha256,
    leased_catalog_receipt,
)
from .component_recipe import (
    RecipeError,
    check_compatibility,
    install_from_recipe,
    recipe_digest,
    validate_recipe,
)
from .component_runner import build_wheelpack_spec, run_component

_ID = "extract-article"
_RECIPE = "components/extract/extract-article/recipe.json"
_MAX_RECIPE_BYTES = 256 * 1024


def _same_recipe_file(left: os.stat_result, right: os.stat_result) -> bool:
    return (stat.S_ISREG(right.st_mode) and bool(right.st_ino)
            and not (getattr(right, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
            and os.path.samestat(left, right) and left.st_size == right.st_size
            and left.st_mtime_ns == right.st_mtime_ns)


def _bundled_recipe_bytes(base: Path) -> bytes | None:
    # This is a fixed, application-owned path, not a general untrusted-path reader.
    path = base / "market" / _RECIPE
    try:
        directories = [parent for parent in reversed(path.parents) if parent == base or base in parent.parents]
        for directory in directories:
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return None
        admitted = path.lstat()
        if not _same_recipe_file(admitted, admitted) or admitted.st_size > _MAX_RECIPE_BYTES:
            return None
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not _same_recipe_file(admitted, opened):
                return None
            raw = stream.read(_MAX_RECIPE_BYTES + 1)
            if (len(raw) != opened.st_size or not _same_recipe_file(opened, os.fstat(stream.fileno()))
                    or not _same_recipe_file(opened, path.lstat())):
                return None
    except (FileNotFoundError, NotADirectoryError):
        return None
    return raw


def _signed_recipe(entry: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Return the catalog-bound document and the hash of its consumed bytes."""
    if entry.get("recipe_file") != _RECIPE or "extract.article" not in (entry.get("provides") or []):
        raise ValueError("签名目录未声明指定的正文提取能力")
    for base in dict.fromkeys((application_dir(), bundle_root())):
        recipe_bytes = _bundled_recipe_bytes(base)
        if recipe_bytes is None:
            continue
        recipe = json.loads(recipe_bytes)
        if (isinstance(recipe, dict) and recipe.get("id") == _ID and recipe.get("name") == _ID
                and recipe.get("version") == entry.get("version") and recipe_digest(recipe) == entry["recipe_digest"]):
            # The signed catalog binds the canonical digest. The raw digest
            # is evidence of the bytes actually parsed, not a trust decision.
            return recipe, hashlib.sha256(recipe_bytes).hexdigest()
    raise ValueError("没有与已签目录相符的本地正文组件配方；没有访问网络")


def extract_article(project: Path, html: str) -> tuple[str, dict[str, str]]:
    raw = html.encode("utf-8")
    if not raw or len(raw) > MAX_HTML or not html.lstrip().startswith("<"):
        raise ValueError("正文组件仅接受不超过 2 MiB 的 HTML")
    entries = [e for e in local_market_components() if e.get("id") == _ID and e.get("kind") == "wheel-pack"]
    if len(entries) != 1:
        raise ValueError("当前宿主签名目录未唯一列出 extract-article")
    entry = entries[0]
    recipe, recipe_raw_sha256 = _signed_recipe(entry)
    component_root = project / "components"
    receipts = [r for r in market_receipts((component_root,)) if matches_catalog(r, entry)]
    if len(receipts) != 1:
        raise ValueError("请通过当前项目的市场安装与宿主签名目录版本匹配的 extract-article")
    validate_recipe(recipe)
    artifacts = check_compatibility(recipe)
    archive_map = {a["url"]: a for a in artifacts}
    if (not archive_map or len(archive_map) != len(artifacts)
            or any(a.get("format") != "whl" or a.get("extract_to") != "site-packages"
                   or str(a.get("source") or "remote").lower() != "remote" for a in artifacts)):
        raise ValueError("正文组件配方没有声明唯一、支持的 wheel 来源")

    with tempfile.TemporaryDirectory(prefix="omnicrawler-article-") as temp:
        workspace = Path(temp)
        captured: dict[str, Path] = {}
        try:
            # Coordinate only with official publication/uninstall while copying
            # original archives. Do not hold the registry lock during assembly
            # or execution: those steps use only the private verified snapshot.
            with leased_catalog_receipt(component_root, receipts[0]) as installed:
                recorded_lock = receipts[0].get(ARTICLE_WHEEL_LOCK_FIELD)
                if (recorded_lock is not None
                        and recorded_lock != article_wheel_lock_sha256(entry["recipe_digest"], artifacts)):
                    raise ValueError("正文组件项目依赖锁与当前配方或宿主不一致；未读取原始 wheel")
                sources = installed / ".article-wheels"
                if sources.is_symlink() or sources.is_junction() or not sources.is_dir():
                    raise ValueError("缺少可复核的原始 wheel；请通过当前项目市场重新安装 extract-article")
                for index, (url, art) in enumerate(archive_map.items()):
                    destination = workspace / f"archive-{index}.whl"
                    _capture_article_archive(sources / art["sha256"], destination, art)
                    captured[url] = destination
        except RecipeInstallError as exc:
            raise ValueError("正文组件的 wheel 安装凭据缺失或已变化；请刷新项目市场") from exc

        def take_archive(url: str, destination: Path) -> None:
            archive = captured.pop(url)
            try:
                # Both paths are private; no installed archive is reopened.
                destination.hardlink_to(archive)
            except OSError:
                # Some Windows or mounted temporary roots do not support links.
                with archive.open("rb") as src, destination.open("xb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)

        assembled = install_from_recipe(recipe, workspace, downloader=take_archive)
        spec = build_wheelpack_spec(Path(assembled["path"]))
        answer = run_component(spec, {"html": html}, timeout=30, article_operation=True)
    body = answer.get("text")
    if (answer.get("ok") is not True or answer.get("operation") != OPERATION
            or answer.get("input_sha256") != hashlib.sha256(raw).hexdigest()
            or not isinstance(body, str) or not body.strip() or len(body.encode("utf-8")) > MAX_TEXT):
        raise ValueError("正文结果为空或与本次业务调用不符；库加载探针不算提取成功")
    return body, {"component": _ID, "version": entry["version"], "operation": OPERATION,
                  "recipe_digest": entry["recipe_digest"], "recipe_raw_sha256": recipe_raw_sha256,
                  "input_sha256": answer["input_sha256"]}


def _capture_article_archive(blob: Path, destination: Path, artifact: dict[str, Any]) -> None:
    bound = artifact["size"]
    if (type(bound) is not int or not 0 < bound <= MAX_ARTICLE_WHEEL_BYTES or blob.is_symlink()
            or blob.is_junction() or not blob.is_file() or blob.stat().st_size != bound):
        raise ValueError("正文组件的原始 wheel 缺失或大小不符；请从项目市场重新安装")
    digest = hashlib.sha256()
    with blob.open("rb") as src, destination.open("xb") as dst:
        remaining = bound
        while remaining:
            data = src.read(min(remaining, 1024 * 1024))
            if not data:
                raise ValueError("正文组件 wheel 不完整")
            digest.update(data)
            dst.write(data)
            remaining -= len(data)
        if src.read(1):
            raise ValueError("正文组件 wheel 超过签名长度")
    if digest.hexdigest() != artifact["sha256"]:
        raise RecipeError("正文组件 wheel 哈希不符")
