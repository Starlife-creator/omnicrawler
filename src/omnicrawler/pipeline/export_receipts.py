"""Bounded-memory receipts for default exports inside their output directory."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from ..core.utils import json_text
from ..security.paths import require_workspace_path


def validate_default_export_directory(workspace: Path) -> Path:
    root = require_workspace_path(workspace.resolve() / "output", root=workspace,
                                  what="default export directory")
    if root.is_dir():
        for entry in root.iterdir():
            require_workspace_path(entry, root=root, what="default export destination")
    return root


def _capture_at(root: Path, files: dict[str, Any]) -> dict[str, Any]:
    receipts: dict[str, Any] = {}
    for value in files.values():
        if not isinstance(value, str):
            raise TypeError("Default export file path must be a string")
        path = require_workspace_path(value, root=root, what="default export file")
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
                size += len(block)
        receipts[path.relative_to(root).as_posix()] = {
            "sha256": digest.hexdigest(), "size": size,
        }
    return receipts


def capture_export_receipts(workspace: Path, result: dict[str, Any]) -> dict[str, Any]:
    files = result.get("files", {})
    if not isinstance(files, dict):
        raise TypeError("Default export files must be a mapping")
    return _capture_at(validate_default_export_directory(workspace), files)


def _required_record_readbacks_match(
    root: Path, result: dict[str, Any], receipts: dict[str, Any], *,
    verify_jsonl: bool, verify_csv: bool, verify_xlsx: bool, verify_parquet: bool,
) -> bool:
    files, delivery, count = result.get("files"), result.get("delivery"), result.get("records")
    if not isinstance(files, dict) or not isinstance(delivery, dict) or type(count) is not int or count < 0:
        return False
    for required, kind, leaf, section in (
        (verify_jsonl, "jsonl", "records.jsonl", "jsonl_readback"),
        (verify_csv, "csv", "records.csv", "records_csv_readback"),
        (verify_xlsx, "xlsx", "extraction_results.xlsx", "records_xlsx_readback"),
        (verify_parquet, "parquet", "records.parquet", "records_parquet_readback"),
    ):
        if not required:
            continue
        # Compare the declared role to the known writer path, not a resolved stored path.
        matched = delivery.get(section)
        if (files.get(kind) != str(root / leaf) or leaf not in receipts
                or not isinstance(matched, dict) or matched.get("status") != "matched"
                or type(matched.get("records")) is not int or matched["records"] != count):
            return False
    return True


def export_receipts_match(
    workspace: Path, result: dict[str, Any], receipts: object, *,
    verify_jsonl: bool = False, verify_csv: bool = False, verify_xlsx: bool = False, verify_parquet: bool = False,
) -> bool:
    if not isinstance(receipts, dict):
        return False
    try:
        binary_readback = verify_xlsx or verify_parquet
        if not (verify_jsonl or verify_csv or binary_readback):
            return capture_export_receipts(workspace, result) == receipts
        root = validate_default_export_directory(workspace)
        if not isinstance(result, dict) or not _required_record_readbacks_match(
            root, result, receipts, verify_jsonl=verify_jsonl, verify_csv=verify_csv,
            verify_xlsx=verify_xlsx, verify_parquet=verify_parquet,
        ):
            return False
        captured = _capture_at(root, result["files"])
        # As with typed record counts, bool/float must not be treated as a byte count.
        return json_text(captured) == json_text(receipts) if binary_readback else captured == receipts
    except (OSError, ValueError, TypeError, RecursionError):
        return False
