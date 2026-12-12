"""Local, opt-in Markdown handoff. Never re-fetch a page, include raw bytes or overwrite a target."""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import stat
from collections import Counter
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from ..core.config import AppConfig
from ..core.models import CrawlRequest, FetchResult
from ..extraction.extractors import decode_body
from ..extraction.page_markdown import PageMarkdownError, render_page
from ..pipeline._reprocess_source import archived_content_type, latest_source_archives
from ..quality.delivery_privacy import DeliveryPrivacy, delivery_privacy
from .delivery_bundle import _delivery_run

_MAX_SOURCES = 100
_MAX_PAGE = 2 * 1024 * 1024
_MAX_READ = 16 * 1024 * 1024
_MAX_WRITE = 4 * 1024 * 1024
_HTML = {"text/html", "application/xhtml+xml"}
_HEX = re.compile("[0-9a-f]{64}")


class _Snapshot:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        self.connection.row_factory = sqlite3.Row
        return [dict(row) for row in self.connection.execute(sql, params)]


def _source(root: Path, workspace: Path, row: dict[str, Any], budget: int) -> FetchResult:
    result, _ = read_archived_source(root, workspace, row, budget, label="HTML", suffixes={".htm", ".html", ".xht", ".xhtml"})
    return result


def read_archived_source(
    root: Path, workspace: Path, row: dict[str, Any], budget: int, *, label: str, suffixes: set[str],
) -> tuple[FetchResult, os.stat_result]:
    """Read only a matching bounded raw object. Each consumer selects its own allowed type."""
    fingerprint, digest = row["request_fingerprint"], row["content_sha256"]
    if not isinstance(fingerprint, str) or not _HEX.fullmatch(fingerprint) or not isinstance(digest, str) or not _HEX.fullmatch(digest):
        raise PageMarkdownError("归档来源标识或摘要无效")
    if not row["raw_path"]:
        raise PageMarkdownError(f"所选 {label} 没有本次版本的本地归档；未重新下载，请检查 incremental.archive_raw")
    path = Path(row["raw_path"])
    # Only the host's allowlisted raw/<request>_<hash> object is eligible, never
    # another path supplied by SQLite (even one leading to an otherwise readable file).
    if (not root.is_relative_to(workspace) or root.resolve() != root or path.parent != root
            or path.stem != f"{fingerprint}_{digest[:12]}" or path.suffix.lower() not in suffixes
            or path.is_symlink() or getattr(path, "is_junction", lambda: False)() or not path.is_file()):
        raise PageMarkdownError(f"{label} 归档路径无效、非普通文件或不在本工作区的原始响应目录")
    with os.fdopen(
        os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                | getattr(os, "O_BINARY", 0)), "rb",
    ) as handle:
        file_stat = os.fstat(handle.fileno())
        if (not stat.S_ISREG(file_stat.st_mode) or file_stat.st_size > budget or row["size_bytes"] > budget):
            raise PageMarkdownError(f"{label} 来源超过读取限额；没有截断交付")
        data = handle.read(budget + 1)
    if len(data) != row["size_bytes"] or len(data) > budget or hashlib.sha256(data).hexdigest() != digest:
        raise PageMarkdownError(f"{label} 归档长度或 SHA-256 与该次来源回执不符")
    return FetchResult(CrawlRequest(str(row["url"])), str(row["final_url"]), int(row["status_code"]),
                       {"content-type": archived_content_type(row)}, data, 0.0), file_stat


def export_page_markdown(
    config: AppConfig, target: Path, run_id: str, *, record_id: str | None = None,
    privacy: DeliveryPrivacy | None = None,
) -> dict[str, Any]:
    """Write one readable .md for record-producing HTML sources in a single finished run."""
    if target.suffix.lower() != ".md":
        raise PageMarkdownError("正文交付仅接受新的 .md 文件")
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    policy = privacy if privacy is not None else delivery_privacy(config, sharing=True)
    if policy.enabled and (policy.rules or policy.hints):
        raise PageMarkdownError("整页正文无法保证逐字段脱敏规则，请使用选择字段的 delivery create")
    workspace = config.workspace.resolve()
    settings = config.section("storage").get("objects", {})
    local_dir = settings.get("local_directory", ".") if isinstance(settings, dict) else "."
    root = workspace / str(local_dir) / "raw"
    sources: list[dict[str, str]] = []
    skipped: Counter[str] = Counter()
    sizes = 0
    payload = bytearray()
    with _delivery_run(workspace / "state.sqlite3", run_id) as (connection, run):
        rows = latest_source_archives(_Snapshot(connection), run_id, record_sources_only=True,
                                      record_id=record_id, limit=_MAX_SOURCES + 1)
        if len(rows) > _MAX_SOURCES:
            raise PageMarkdownError("运行来源超过 Markdown 页数限额，请用 --record-id 选择单页")
        for row in rows:
            if row["content_type"] not in _HTML:
                skipped["not_html"] += 1
                continue
            if row["status_code"] is not None and not 200 <= row["status_code"] < 300:
                skipped["not_success"] += 1
                continue
            result = _source(root, workspace, row, min(_MAX_PAGE, _MAX_READ - sizes))
            sizes += len(result.body)
            markdown, scope = render_page(decode_body(result), base_url=result.final_url, sanitize=policy.sanitize)
            if not markdown:
                skipped["no_readable_content"] += 1
                continue
            identifier = str(row["request_fingerprint"])
            # No page-provided titles, raw URLs, query strings or filesystem paths in source labels.
            source = {"request_fingerprint": identifier, "content_sha256": row["content_sha256"], "selection": scope}
            separator = "\n---\n\n" if sources else ""
            block = f"{separator}> 来源：`{identifier}` · 正文区域：`{scope}`\n\n{markdown}\n".encode()
            if len(payload) + len(block) > _MAX_WRITE:
                raise PageMarkdownError("Markdown 超过合计输出限额；没有生成不完整文件")
            payload.extend(block)
            sources.append(source)
    if not sources:
        raise PageMarkdownError("指定运行/记录没有可交付的 HTML 正文（需要有记录的页面及其本地归档）")
    # Atomic no-clobber even when another task creates the chosen name concurrently.
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=".page-md-", delete=False) as stage:
            temporary = Path(stage.name)
            stage.write(payload)
        if os.name == "nt":
            temporary.rename(target)
        else:
            os.link(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {"format": "omnicrawler-page-markdown-v1", "run": run, "pages": len(sources), "sources": sources,
            "skipped": dict(skipped), "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
            "output": str(target), "privacy_enabled": policy.enabled}
