"""采集产物与文档处理核心之间的来源协议。

这个模块只输出通用 JSONL，PDF 核心不需要了解采集器的数据库结构。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..core.artifact_kinds import CATEGORY_PDF, artifact_directory_key
from ..core.safe_data import safe_json_loads
from ..core.utils import atomic_write, utcnow
from ..security.paths import require_workspace_path
from ..state import StateStore
from ..state.browser_selection import BROWSER_SELECTION_KEY

if TYPE_CHECKING:
    from ..core.config import AppConfig


def _pdf_directory(workspace: Path, object_root: str = ".") -> Path:
    return require_workspace_path(
        workspace.resolve() / object_root / artifact_directory_key(CATEGORY_PDF),
        root=workspace, what="PDF 附件输入目录",
    )


def pdf_input_dir(config: AppConfig) -> Path:
    """Crawler PDF files live under the object store root, not beside it."""
    objects = config.section("storage").get("objects", {})
    object_root = str(objects.get("local_directory", ".")) if isinstance(objects, dict) else "."
    return _pdf_directory(config.workspace, object_root)


def write_configured_pdf_source_manifest(
    config: AppConfig, state: StateStore, *, run_id: str | None = None,
    current_sources: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Write history as before; optionally carry only verified current sources to the workbench."""
    return _write_pdf_source_manifest(config.workspace, pdf_input_dir(config), state, run_id, current_sources)


def write_pdf_source_manifest(
    workspace: Path,
    state: StateStore,
    *,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Write the manifest for a workspace using the default local object store."""
    return _write_pdf_source_manifest(workspace, _pdf_directory(workspace), state, run_id)


def _write_pdf_source_manifest(
    workspace: Path, pdf_dir: Path, state: StateStore, run_id: str | None,
    current_sources: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """将已下载 PDF 的 URL、父页、批次和哈希写入来源清单。"""
    pdf_dir.mkdir(parents=True, exist_ok=True)
    rows = state.rows(
        """
        WITH current_artifacts AS (
            SELECT * FROM run_artifacts WHERE run_id=? AND lower(local_path) LIKE '%.pdf'
        ), manifest_artifacts AS (
            SELECT * FROM current_artifacts
            UNION ALL
            SELECT a.id,a.run_id,a.request_fingerprint,a.source_url,a.local_path,
                   a.content_type,a.size_bytes,a.sha256,a.created_at FROM artifacts a
            WHERE NOT EXISTS (
                SELECT 1 FROM current_artifacts r WHERE r.source_url=a.source_url AND r.sha256=a.sha256
            )
        )
        SELECT a.run_id, a.request_fingerprint, a.source_url, a.local_path,
               a.content_type, a.size_bytes, a.sha256, a.created_at,
               f.parent_url, f.meta_json
        FROM manifest_artifacts AS a
        LEFT JOIN frontier AS f ON f.fingerprint = a.request_fingerprint
        WHERE lower(a.local_path) LIKE '%.pdf'
        ORDER BY a.created_at, a.id, a.request_fingerprint
        """, (run_id,),
    )
    verified_hashes: dict[Path, str] = {}
    items: list[dict[str, Any]] = []
    missing = 0
    run_missing = run_verified = 0
    run_contents: set[str] = set()
    for row in rows:
        current = bool(run_id and row["run_id"] == run_id)
        # B06-004：DB 内 local_path 不应含 `~`；不走 expanduser，防止 DB 数据污染时
        # 意外展开到用户目录。
        #
        # ★ 改为复用 `require_workspace_path`（2026-11-24）：这里原先自己写了一遍
        # 「Path(str(...)) + resolve + parents 包含判定」，而那份实现有两个毛病：
        #   1. 相对 local_path 会按**进程 cwd** 解析（`Path(str)` 不挂基准目录），
        #      于是合法记录在 cwd ≠ workspace 时被误判越界；
        #   2. 判定用 `workspace.resolve() not in path.parents`——路径**等于**
        #      workspace 时 parents 不含它，判定与 `require_workspace_path` 不一致。
        # 全仓已有统一工具，就不该在这里再造一份口径。
        # 符号链接由 `resolve()` + `relative_to` 覆盖（解析后就落在链接目标上）。
        path = require_workspace_path(
            str(row["local_path"]), root=workspace, what="PDF 交付路径"
        )
        if not path.is_file():
            missing += 1
            if current:
                run_missing += 1
            continue
        if path.stat().st_size != row["size_bytes"]:
            raise ValueError("PDF 交付大小与完成记录不一致")
        if path not in verified_hashes:
            with path.open("rb") as handle:
                verified_hashes[path] = hashlib.file_digest(handle, "sha256").hexdigest()
        if verified_hashes[path] != row["sha256"]:
            raise ValueError("PDF 交付哈希与完成记录不一致")
        if current:
            run_verified += 1
            run_contents.add(verified_hashes[path])
        request_meta = safe_json_loads(row.get("meta_json") or "{}", default={})
        if isinstance(request_meta, dict):
            request_meta.pop(BROWSER_SELECTION_KEY, None)
        item = {
            "filename": path.name,
            "file_path": str(path),
            "source_url": row["source_url"],
            "parent_url": row.get("parent_url"),
            "crawl_run_id": row["run_id"],
            "current_run": current,
            "request_fingerprint": row["request_fingerprint"],
            "content_type": row["content_type"],
            "size_bytes": row["size_bytes"],
            "sha256": row["sha256"],
            "verification": "verified_file",
            "downloaded_at": row["created_at"],
            "request_meta": request_meta,
        }
        items.append(item)
        if current_sources is not None and item["current_run"] and path.is_relative_to(pdf_dir):
            # Pass only the negotiated source contract, not frontier/request metadata.
            current_sources.append({"file_path": str(path), "sha256": verified_hashes[path],
                                    "source_url": str(row["source_url"])})
    payload = "".join(
        json.dumps(item, ensure_ascii=False, sort_keys=True, default=str) + "\n"
        for item in items
    ).encode("utf-8")
    manifest = pdf_dir / "source_manifest.jsonl"
    atomic_write(manifest, payload)
    return {
        "path": str(manifest),
        "documents": len(items),
        "missing_files": missing,
        # The combined manifest can include history and several origins for the
        # same bytes. Neither file integrity nor an empty queue proves recall.
        "run_evidence": {
            "source_receipts": run_verified + run_missing,
            "verified_receipts": run_verified,
            "missing_receipts": run_missing,
            "distinct_contents": len(run_contents),
            "evidence": "file_integrity_only",
            "site_coverage": "unknown",
        } if run_id else None,
        "generated_at": utcnow(),
    }
