"""Explicit offline OCR executable protocol; never import wheels into the host."""
from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..core.runtime_paths import application_dir, portable_data_root
from .component_compatibility import check_registry
from .component_manager import ComponentManager, _safe_component_path, _verify_ed25519
from .component_registry import (
    contained_path,
    read_document,
    recover_document,
    registry_lock,
    safe_identifier,
)
from .component_trust import describe_missing, load_trusted_key


@dataclass(frozen=True, slots=True)
class OCRRuntime:
    directory: Path
    executable: Path
    engine: str
    version: str


def default_component_manager() -> ComponentManager:
    """运行期用的组件管理器（信任根按两级查找）。

    信任根解析收口到 ``services.component_trust``：随包
    ``configs/component_trust.pub.pem`` 兜底，显式配置优先。
    **没有信任根就拒绝**——不存在"跳过验签"的降级路径。
    """
    root = portable_data_root() / ".omnicrawler/components"
    key = load_trusted_key()
    if key is None:
        raise ValueError(describe_missing())
    return ComponentManager(root, trusted_public_key=key)


@contextmanager
def leased_ocr_runtime(name: str, *, engine: str, manager: ComponentManager | None = None,
                       market_root: Path | None = None) -> Iterator[OCRRuntime]:
    safe_identifier(name)
    manager = manager or default_component_manager()
    if manager.trusted_public_key is None:
        raise ValueError("OCR运行入口需要受信组件签名")
    with registry_lock(manager.root):
        recover_document(manager.root)
        installed = manager._installed()
        entry = installed.get(name)
        if entry is None:
            from .component_market_inventory import local_market_components, market_receipts, matches_catalog

            roots = ((market_root,) if market_root is not None else ()) + (application_dir() / "components",)
            receipts = [r for r in market_receipts(roots) if r["id"] == name]
            if receipts:
                entry_kind = next((e.get("kind") for e in local_market_components()
                                   if any(matches_catalog(r, e) for r in receipts)), None)
                hint = {
                    "data": "这是语言数据，需要另配 Tesseract 引擎和语言目录。",
                    "wheel-pack": "这是独立 Python Wheel-Pack；已安装不证明模型已就绪，亦不提供原生入口。",
                }.get(str(entry_kind), "语言数据和 Wheel-Pack 都不能替代引擎。")
                model_note = {
                    "ocr-paddle": "离线 Paddle 模型应预先配置。",
                    "ocr-doctr": "首次识别需要预先缓存 docTR 权重。",
                    "ocr-easyocr": "首次识别需要预先缓存 EasyOCR 检测和识别模型。",
                }.get(name, "")
                raise ValueError(f"市场组件 {name} 已有安装凭据，但不是可租用的原生 OCR 运行时。"
                                 f"{hint}{model_note} 请离线导入声明对应引擎、模型及 ocr-file-v1 协议的受信 .ocp 组件。")
            raise ValueError(f"OCR组件未安装: {name}；请离线导入匹配组件")
        check_registry(installed)
        manifest_path = contained_path(manager.root, f".manifests/{name}/{entry['version']}.json")
        signed: dict[str, Any] = read_document(manifest_path)
        signature = str(signed.pop("signature", ""))
        canonical = json.dumps(signed, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        _verify_ed25519(manager.trusted_public_key, canonical, signature)
        for key in ("name", "version", "files", "runtime"):
            if signed.get(key) != entry.get(key):
                raise ValueError("组件运行清单与受信版本不一致")
        runtime = signed.get("runtime", {})
        if runtime.get("protocol") != "ocr-file-v1" or runtime.get("engine") != engine:
            raise ValueError("OCR组件运行协议或引擎不兼容")
        if not runtime.get("model_license"):
            raise ValueError("OCR组件缺少模型许可")
        # Check compatibility against the signed metadata as well, so local
        # registry edits cannot erase platform or dependency constraints.
        check_registry({**installed, name: signed})
        manager._verify_files(entry)
        relative = str(runtime.get("entrypoint", ""))
        _safe_component_path(relative)
        if relative not in entry["files"]:
            raise ValueError("OCR入口不在受信文件清单")
        directory = manager._entry_path(entry)
        paths = list(directory.rglob("*"))
        if any(path.is_symlink() or path.is_junction() for path in paths):
            raise ValueError("OCR组件目录包含链接")
        actual = {path.relative_to(directory).as_posix() for path in paths if path.is_file()}
        if actual != set(entry["files"]):
            raise ValueError("OCR组件文件集合与受信清单不一致")
        executable = contained_path(manager.root, str(directory / relative))
        if executable.suffix.casefold() in {".py", ".bat", ".cmd", ".ps1"}:
            raise ValueError("OCR组件需要独立可执行运行时")
        # Holding the shared transaction lease prevents activation/uninstall
        # while the caller is executing. No new daemon or lock hierarchy.
        yield OCRRuntime(directory, executable, engine, str(entry["version"]))
