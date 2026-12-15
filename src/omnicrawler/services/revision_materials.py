"""Bounded verification of explicit local source material for a revision preview."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from ..security.paths import require_workspace_path

_MAX_TOTAL = 128 * 1024 * 1024
_CHUNK = 1024 * 1024


def _require_local(path: Path) -> None:
    file = path.absolute()
    if (str(path).startswith(("//", "\\\\")) or file.drive.startswith("\\\\")
            or any(part.is_symlink() or part.is_junction() for part in (*reversed(file.parents), file))):
        raise ValueError("请指定本机直连文件")


def read_local_input(path: Path, limit: int) -> bytes:
    _require_local(path)
    if not path.is_file():
        raise ValueError("需要本地文件")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("文件过大")
    return raw


def verify_revision_materials(bundle: dict[str, Any], materials: Any, root: Path) -> dict[str, Any]:
    """Require paths in an explicit manifest; never fetch evidence.source."""
    receipt, _ = _verify_materials(bundle, materials, root, capture_limit=0)
    return receipt


def _verify_materials(
    bundle: dict[str, Any], materials: Any, root: Path, *, capture_limit: int, local_only: bool = False,
    file_limit: int | None = None, total_limit: int = _MAX_TOTAL,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Optionally retain the exact hashed bytes for a bounded, two-source link review."""
    if (type(total_limit) is not int or not 1 <= total_limit <= _MAX_TOTAL
            or (file_limit is not None and (type(file_limit) is not int or not 1 <= file_limit <= total_limit))):
        raise ValueError("修订材料字节预算无效")
    snapshots: dict[str, bytes] = {}
    if not isinstance(materials, dict) or any(not isinstance(key, str) for key in materials):
        raise ValueError("材料清单须为修订 ID 到本地相对文件名的 JSON 对象")
    declared: dict[str, set[str]] = {}
    for rev in bundle["revisions"]:
        declared.setdefault(rev["revision"], set()).add(rev["evidence"]["sha256"])
    if set(materials) - set(declared):
        raise ValueError("材料清单含未出现在本次输入中的修订 ID")
    issues = []
    verified = 0
    total = 0
    cache: dict[Path, str] = {}
    captured: dict[Path, bytes] = {}
    for revision, digests in sorted(declared.items()):
        if len(digests) != 1:
            issues.append({"revision": revision, "reason": "conflicting_digests"})
            continue
        if revision not in materials:
            issues.append({"revision": revision, "reason": "not_supplied"})
            continue
        hint = materials[revision]
        if not isinstance(hint, str) or not hint or hint != hint.strip() or len(hint) > 2048:
            raise ValueError("本地材料路径须为去首尾空格的非空相对文件名")
        relative = Path(hint)
        if relative.is_absolute() or relative.drive or relative.root or ".." in relative.parts or hint.startswith("~"):
            raise ValueError("本地材料须位于明确选中清单的目录内")
        if capture_limit or local_only:
            _require_local(root / relative)
        path = require_workspace_path(relative, root=root, what="修订材料")
        if path not in cache:
            if not path.is_file():
                issues.append({"revision": revision, "reason": "not_a_local_file"})
                continue
            sha = hashlib.sha256()
            payload = bytearray()
            try:
                with path.open("rb") as stream:
                    file_bytes = 0
                    while True:
                        limit = min(_CHUNK, total_limit - total + 1)
                        if file_limit is not None:
                            limit = min(limit, file_limit - file_bytes + 1)
                        chunk = stream.read(limit)
                        if not chunk:
                            break
                        file_bytes += len(chunk)
                        if file_limit is not None and file_bytes > file_limit:
                            raise ValueError("单份修订材料超过指定字节上限")
                        total += len(chunk)
                        if total > total_limit:
                            if total_limit == _MAX_TOTAL:
                                raise ValueError("修订材料累计超过 128 MiB")
                            raise ValueError("修订材料累计超过指定字节上限")
                        sha.update(chunk)
                        if capture_limit:
                            if len(payload) + len(chunk) > capture_limit:
                                raise ValueError("关联复核的每件材料最多 2 MiB")
                            payload.extend(chunk)
            except FileNotFoundError:
                issues.append({"revision": revision, "reason": "not_a_local_file"})
                continue
            cache[path] = sha.hexdigest()
            if capture_limit:
                captured[path] = bytes(payload)
        if cache[path] == next(iter(digests)):
            verified += 1
            if capture_limit:
                snapshots[revision] = captured[path]
        else:
            issues.append({"revision": revision, "reason": "digest_mismatch"})
    return {"verified_revisions": verified, "expected_revisions": len(declared),
            "bytes_read": total, "issues": issues, "source_identity_authenticated": False}, snapshots
