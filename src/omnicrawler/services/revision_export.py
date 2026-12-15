"""Export an explicit, reviewed correction scope as a separate local snapshot."""
from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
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


def _chunks(snapshot: dict[str, Any]) -> Iterator[str]:
    # Encode one bounded record at a time. Avoid a hash update and a write for
    # every JSON token, without materializing the entire expanded snapshot.
    encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    yield "{"
    for i, (key, value) in enumerate(snapshot.items()):
        yield ("," if i else "") + encoder.encode(key) + ":"
        if isinstance(value, list):
            yield "["
            for j, item in enumerate(value):
                yield ("," if j else "") + encoder.encode(item)
            yield "]"
        else:
            yield encoder.encode(value)
    yield "}"


def _encoded(snapshot: dict[str, Any]) -> Iterator[bytes]:
    size = 0
    for chunk in _chunks(snapshot):
        data = chunk.encode("utf-8")
        size += len(data)
        if size > 32 * 1024 * 1024:
            raise ValueError("修订快照超过 32 MiB")
        yield data


def _write(snapshot: dict[str, Any], target: Path) -> str:
    digest = hashlib.sha256()
    temporary = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=".revision-", delete=False) as stream:
            temporary = Path(stream.name)
            for data in _encoded(snapshot):
                stream.write(data)
                digest.update(data)
        _publish(temporary, target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return digest.hexdigest()


def _snapshot(bundle: dict[str, Any], input_sha256: str) -> dict[str, Any]:
    report = preview_revisions(bundle)
    if report["status"] != "ready_for_review" or not report["changes"]:
        raise ValueError("修订链未完整确认或没有选中更正")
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
    return {
        "format": "omnicrawler-revision-snapshot-v1", "input_sha256": input_sha256,
        "base_revision": base_id, "reviewed_chain": report["applied_to_preview"],
        "selection": bundle.get("selection", {}), "change_counts": report["change_counts"],
        "records": records, "changes": report["changes"], "source_bytes_verified": True,
        "source_identity_authenticated": False,
    }


def check_continuation(raw: bytes, expected: str, bundle: dict[str, Any],
                       snapshot: dict[str, Any], *, preview: bool = False) -> dict[str, Any]:
    old = load_unique_json(raw)
    prior = _snapshot(old, hashlib.sha256(raw).hexdigest())
    digest = hashlib.sha256()
    for chunk in _encoded(prior):
        digest.update(chunk)
    if digest.hexdigest() != expected:
        raise ValueError("上次输入重建的快照与上次导出回执不一致")
    prefix = prior["reviewed_chain"]
    chain = snapshot["reviewed_chain"]
    if (chain[:len(prefix)] != prefix
            or prior["selection"] != snapshot["selection"]):
        raise ValueError("续接须保持基线与所选范围，且只在原链末尾追加修订")
    # Include unselected writes and locators. JSON encoding distinguishes true, 1 and 1.0.
    previous_ids = set(prefix)

    def history(data: dict[str, Any]) -> set[str]:
        return {json.dumps(r, sort_keys=True, ensure_ascii=False) for r in data["revisions"]
                if r["revision"] in previous_ids}

    if history(old) != history(bundle):
        raise ValueError("续接输入改写了已核对的修订内容或证据")
    added = len(snapshot["changes"]) - len(prior["changes"])
    if added < 0 or (not preview and not added):
        raise ValueError("追加修订中没有选中的新更正")
    return {"previous_sha256": expected, "new_revisions": len(chain) - len(prefix), "new_changes": added}


def export_revision_snapshot(
    fixture: Path, manifest: Path, input_sha256: str, output: Path, *,
    previous_input: Path | None = None, previous_sha256: str | None = None,
) -> dict[str, Any]:
    """Include all baseline fields. Selection controls only which changes are carried forward."""
    raw = read_local_input(fixture, 2 * 1024 * 1024)
    materials = load_unique_json(read_local_input(manifest, 128 * 1024))
    prior = read_local_input(previous_input, 2 * 1024 * 1024) if previous_input is not None else None
    return export_revision_bytes(raw, materials, manifest.parent.resolve(), input_sha256, output,
                                 previous=prior, previous_sha256=previous_sha256)


def export_revision_bytes(
    raw: bytes, materials: Any, root: Path, input_sha256: str, output: Path, *,
    previous: bytes | None = None, previous_sha256: str | None = None,
    material_file_limit: int | None = None, material_total_limit: int | None = None,
) -> dict[str, Any]:
    """Use the same verification and publication path for prepared and extracted revisions."""
    _require_local(output)
    if output.suffix.lower() != ".json" or not output.parent.is_dir() or ":" in output.name or ".." in output.parts:
        raise ValueError("请指定已有目录内的新 JSON 文件")
    if output.exists():
        raise FileExistsError("快照目标已存在，拒绝替换")
    if (previous is None) != (previous_sha256 is None):
        raise ValueError("续接须同时提供上次修订输入和上次导出回执的 sha256")
    if max(len(raw), len(previous or b"")) > 2 * 1024 * 1024:
        raise ValueError("修订输入超过 2 MiB")
    if hashlib.sha256(raw).hexdigest() != input_sha256:
        raise ValueError("修订输入与已核对的摘要不一致，请重新预览")
    bundle = load_unique_json(raw)
    snapshot = _snapshot(bundle, input_sha256)
    result: dict[str, Any] = {}
    if previous is not None and previous_sha256 is not None:
        result["continuation"] = check_continuation(previous, previous_sha256, bundle, snapshot)
    limits = {} if material_total_limit is None else {"total_limit": material_total_limit}
    receipt, _ = _verify_materials(bundle, materials, root, capture_limit=0, local_only=True,
                                    file_limit=material_file_limit, **limits)
    if receipt["issues"]:
        raise ValueError("修订材料不齐全或摘要不一致")
    sha = _write(snapshot, output)
    return {**result, "output": str(output), "sha256": sha, "input_sha256": input_sha256,
            "records": len(snapshot["records"]), "change_counts": snapshot["change_counts"],
            "source_bytes_verified": True, "source_identity_authenticated": False, "published": False}
