"""Resolve one published article component from this project; never execute its editable install tree."""
from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path
from typing import Any

from ..core.runtime_paths import application_dir, bundle_root
from .article_operation import MAX_HTML, MAX_TEXT, OPERATION
from .component_market_inventory import local_market_components, market_receipts, matches_catalog
from .component_recipe import check_compatibility, install_from_recipe, recipe_digest
from .component_runner import build_wheelpack_spec, run_component

_ID = "extract-article"
_RECIPE = "components/extract/extract-article/recipe.json"


def _signed_recipe(entry: dict[str, Any]) -> dict[str, Any]:
    if entry.get("recipe_file") != _RECIPE or "extract.article" not in (entry.get("provides") or []):
        raise ValueError("签名目录未声明指定的正文提取能力")
    for base in dict.fromkeys((application_dir(), bundle_root())):
        path = base / "market" / _RECIPE
        if not path.is_file() or path.stat().st_size > 256 * 1024:
            continue
        recipe = json.loads(path.read_bytes())
        if (isinstance(recipe, dict) and recipe.get("id") == _ID and recipe.get("name") == _ID
                and recipe.get("version") == entry.get("version") and recipe_digest(recipe) == entry["recipe_digest"]):
            return recipe
    raise ValueError("没有与已签目录相符的本地正文组件配方；没有访问网络")


def extract_article(project: Path, html: str) -> tuple[str, dict[str, str]]:
    raw = html.encode("utf-8")
    if not raw or len(raw) > MAX_HTML or not html.lstrip().startswith("<"):
        raise ValueError("正文组件仅接受不超过 2 MiB 的 HTML")
    entries = [e for e in local_market_components() if e.get("id") == _ID and e.get("kind") == "wheel-pack"]
    if len(entries) != 1:
        raise ValueError("当前宿主签名目录未唯一列出 extract-article")
    entry = entries[0]
    recipe = _signed_recipe(entry)
    receipts = [r for r in market_receipts((project / "components",)) if matches_catalog(r, entry)]
    if len(receipts) != 1:
        raise ValueError("请通过当前项目的市场安装与宿主签名目录版本匹配的 extract-article")
    artifacts = check_compatibility(recipe)
    sources = Path(receipts[0]["path"]) / ".article-wheels"
    if sources.is_symlink() or sources.is_junction() or not sources.is_dir():
        raise ValueError("缺少可复核的原始 wheel；请通过当前项目市场重新安装 extract-article")
    archive_map = {a["url"]: a for a in artifacts}
    if (len(archive_map) != len(artifacts)
            or any(a.get("format") != "whl" or a.get("extract_to") != "site-packages" for a in artifacts)):
        raise ValueError("正文组件配方没有声明唯一、支持的 wheel 来源")

    def copy_archive(url: str, destination: Path) -> None:
        art = archive_map[url]
        blob = sources / art["sha256"]
        bound = art["size"]
        if (type(bound) is not int or not 0 < bound <= 64 * 1024**2 or blob.is_symlink()
                or blob.is_junction() or not blob.is_file() or blob.stat().st_size != bound):
            raise ValueError("正文组件的原始 wheel 缺失或大小不符；请从项目市场重新安装")
        # Size bound also applies during the copy. install_from_recipe verifies
        # the hash of the *private copy* against the signed recipe before expansion.
        with blob.open("rb") as src, destination.open("xb") as dst:
            remaining = bound
            while remaining:
                data = src.read(min(remaining, 1024 * 1024))
                if not data:
                    raise ValueError("正文组件 wheel 不完整")
                dst.write(data)
                remaining -= len(data)
            if src.read(1):
                raise ValueError("正文组件 wheel 超过签名长度")

    with tempfile.TemporaryDirectory(prefix="omnicrawler-article-") as temp:
        assembled = install_from_recipe(recipe, Path(temp), downloader=copy_archive)
        spec = build_wheelpack_spec(Path(assembled["path"]))
        answer = run_component(spec, {"html": html}, timeout=30, article_operation=True)
    body = answer.get("text")
    if (answer.get("ok") is not True or answer.get("operation") != OPERATION
            or answer.get("input_sha256") != hashlib.sha256(raw).hexdigest()
            or not isinstance(body, str) or not body.strip() or len(body.encode("utf-8")) > MAX_TEXT):
        raise ValueError("正文结果为空或与本次业务调用不符；库加载探针不算提取成功")
    return body, {"component": _ID, "version": entry["version"], "operation": OPERATION,
                  "recipe_digest": entry["recipe_digest"], "input_sha256": answer["input_sha256"]}
