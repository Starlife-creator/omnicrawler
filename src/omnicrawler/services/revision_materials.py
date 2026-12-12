"""Bounded verification of explicit local source material for a revision preview."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from ..security.paths import require_workspace_path

_MAX_TOTAL = 128 * 1024 * 1024
_CHUNK = 1024 * 1024


def verify_revision_materials(bundle: dict[str, Any], materials: Any, root: Path) -> dict[str, Any]:
    """Require paths in an explicit manifest; never fetch evidence.source."""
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
        path = require_workspace_path(relative, root=root, what="修订材料")
        if path not in cache:
            if not path.is_file():
                issues.append({"revision": revision, "reason": "not_a_local_file"})
                continue
            sha = hashlib.sha256()
            try:
                with path.open("rb") as stream:
                    while chunk := stream.read(min(_CHUNK, _MAX_TOTAL - total + 1)):
                        total += len(chunk)
                        if total > _MAX_TOTAL:
                            raise ValueError("修订材料累计超过 128 MiB")
                        sha.update(chunk)
            except FileNotFoundError:
                issues.append({"revision": revision, "reason": "not_a_local_file"})
                continue
            cache[path] = sha.hexdigest()
        if cache[path] == next(iter(digests)):
            verified += 1
        else:
            issues.append({"revision": revision, "reason": "digest_mismatch"})
    return {"verified_revisions": verified, "expected_revisions": len(declared),
            "bytes_read": total, "issues": issues, "source_identity_authenticated": False}
