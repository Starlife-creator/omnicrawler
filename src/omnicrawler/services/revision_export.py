"""Export an explicit, reviewed correction scope as a separate local snapshot."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .delivery_views import load_unique_json
from .document_facade import preview_revisions
from .revision_materials import _require_local, _verify_materials, read_local_input


def _publish(stage: Path, target: Path) -> None:
    # Both operations fail if the chosen name appeared while writing.
    if os.name == "nt":
        stage.rename(target)
    else:
        os.link(stage, target)


def _write(snapshot: dict[str, Any], target: Path) -> str:
    digest = hashlib.sha256()
    size = 0
    temporary = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=".revision-", delete=False) as stream:
            temporary = Path(stream.name)
            encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            for chunk in encoder.iterencode(snapshot):
                data = chunk.encode("utf-8")
                size += len(data)
                if size > 32 * 1024 * 1024:
                    raise ValueError("修订快照超过 32 MiB")
                stream.write(data)
                digest.update(data)
        _publish(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return digest.hexdigest()


def export_revision_snapshot(fixture: Path, manifest: Path, input_sha256: str, output: Path) -> dict[str, Any]:
    """Include all baseline fields. Selection controls only which changes are carried forward."""
    _require_local(output)
    if output.suffix.lower() != ".json" or not output.parent.is_dir() or ":" in output.name or ".." in output.parts:
        raise ValueError("请指定已有目录内的新 JSON 文件")
    if output.exists():
        raise FileExistsError("快照目标已存在，拒绝替换")
    raw = read_local_input(fixture, 2 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != input_sha256:
        raise ValueError("修订输入与已核对的摘要不一致，请重新预览")
    bundle = load_unique_json(raw)
    report = preview_revisions(bundle)
    if report["status"] != "ready_for_review" or not report["changes"]:
        raise ValueError("修订链未完整确认或没有选中更正")
    materials = load_unique_json(read_local_input(manifest, 128 * 1024))
    receipt, _ = _verify_materials(bundle, materials, manifest.parent.resolve(), capture_limit=0, local_only=True)
    if receipt["issues"]:
        raise ValueError("修订材料不齐全或摘要不一致")

    base_id = report["base_revision"]
    base = next(r for r in bundle["revisions"] if r["revision"] == base_id)
    original = preview_revisions({"schema_version": 1, "base_revision": base_id, "revisions": [base]})
    records = original["records"]
    index = {tuple(row["key"]): row["fields"] for row in records}
    for change in report["changes"]:
        fields = index.get(tuple(change["key"]))
        name = change["field"]
        if fields is None or name not in fields or fields[name] != change["before"]:
            raise ValueError("更正须逐项对应基线已有字段，不能引入新记录或字段")
        fields[name] = change["after"]
    snapshot = {
        "format": "omnicrawler-revision-snapshot-v1", "input_sha256": input_sha256,
        "base_revision": base_id, "reviewed_chain": report["applied_to_preview"],
        "selection": bundle.get("selection", {}), "change_counts": report["change_counts"],
        "records": records, "changes": report["changes"], "source_bytes_verified": True,
        "source_identity_authenticated": False,
    }
    sha = _write(snapshot, output)
    return {"output": str(output), "sha256": sha, "input_sha256": input_sha256,
            "records": len(records), "change_counts": report["change_counts"],
            "source_bytes_verified": True, "source_identity_authenticated": False, "published": False}
