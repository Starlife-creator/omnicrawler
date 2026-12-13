"""Read a verified local source archive without loading any rendering or delivery code."""
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path
from typing import Any

from .models import CrawlRequest, FetchResult

_HEX = re.compile("[0-9a-f]{64}")


class PageMarkdownError(ValueError):
    """A safe, actionable reason for an optional page delivery (never raw input/paths)."""

    retryable = False


def archived_content_type(row: dict[str, Any]) -> str:
    mime = str(row.get("content_type") or "application/octet-stream")
    charset = row.get("charset")
    return f"{mime}; charset={charset}" if charset else mime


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
