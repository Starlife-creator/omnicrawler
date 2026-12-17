"""Read one opted-in PDF generation pinned by an admitted workbench's run reply."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any, TypeGuard

_ID = re.compile(r"[0-9a-f]{32}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_MAX_POINTER = 4096
_MAX_MANIFEST = 512 * 1024
_MAX_FILES = 192
_MAX_SOURCES = 64
_MAX_TOTAL = 64 * 1024 * 1024
_DATABASE = "snapshot.sqlite3"
_SUMMARY = "output/summary.json"
_REQUIRED = {
    "excel": "output/extraction_results.xlsx",
    "results_csv": "output/results.csv",
    "review_csv": "output/review_queue.csv",
    "long_csv": "output/field_values_long.csv",
    "documents_csv": "output/documents.csv",
    "errors_csv": "output/errors.csv",
    "pages_jsonl": "output/pages.jsonl",
    "text_manifest": "output/text_manifest.csv",
    "sources_csv": "output/sources.csv",
    "summary": _SUMMARY,
}
_TEXT_MANIFEST = _REQUIRED["text_manifest"]


class ConfirmedPDFGenerationError(ValueError):
    """Input is missing, stale or inconsistent; never echo paths or source data."""


def _contained(root: Path, relative: str, *, directory: bool = False) -> Path:
    if not isinstance(relative, str) or len(relative) > 1024 or any(
        ch in relative for ch in ("\\", ":", "\x00")
    ):
        raise ConfirmedPDFGenerationError
    is_reserved = getattr(os.path, "isreserved", None) if os.name == "nt" else None
    if os.name == "nt" and not callable(is_reserved):
        raise ConfirmedPDFGenerationError
    parts = relative.split("/")
    if any(not part or part in {".", ".."} or part.endswith((".", " "))
           or (callable(is_reserved) and is_reserved(part)) for part in parts):
        raise ConfirmedPDFGenerationError
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink() or path.is_junction():
            raise ConfirmedPDFGenerationError
    if path.resolve(strict=True) != path or not (path.is_dir() if directory else path.is_file()):
        raise ConfirmedPDFGenerationError
    return path


def _bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ConfirmedPDFGenerationError
    return data


def _digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _object(data: bytes) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ConfirmedPDFGenerationError
        return result

    value = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ConfirmedPDFGenerationError
    return value


def _hex(value: object, regex: re.Pattern[str]) -> TypeGuard[str]:
    return isinstance(value, str) and regex.fullmatch(value) is not None


def _check_delivery(
    generation: Path, project_id: str, files: dict[str, Any], manifest: dict[str, bytes],
    inputs: set[str], document_ids: set[str],
) -> None:
    summary = _object(manifest[_SUMMARY])
    paths = {role: str(generation / path) for role, path in _REQUIRED.items()}
    hashes = {role: files[path]["sha256"] for role, path in _REQUIRED.items() if role != "summary"}
    if (summary.get("project_id") != project_id or summary.get("files") != paths
            or summary.get("sha256") != hashes):
        raise ConfirmedPDFGenerationError
    observed = set()
    leaves = set()
    stream = io.StringIO(manifest[_TEXT_MANIFEST].decode("utf-8-sig"), newline="")
    for row in csv.DictReader(stream):
        doc_id = row["文档ID"]
        rel = Path(row["TXT路径"]).relative_to(generation).as_posix()
        path = Path(rel)
        if (doc_id not in document_ids or doc_id in observed or rel in leaves
                or path.parent.as_posix() != "output/text" or path.suffix != ".txt"
                or files.get(rel) != {"sha256": row["TXT_SHA256"], "size": int(row["TXT字节数"])}):
            raise ConfirmedPDFGenerationError
        observed.add(doc_id)
        leaves.add(rel)
    if observed != document_ids or files.keys() != {_DATABASE, *_REQUIRED.values(), *inputs, *leaves}:
        raise ConfirmedPDFGenerationError


def _check_generation(
    workspace: Path, work_dir: Path, project_config: Path, expected_generation: str | None,
    expected_host_run_id: str, expected_sources: set[tuple[str, str, str]],
) -> tuple[bytes, str]:
    if not _hex(expected_generation, _ID) or not expected_host_run_id or not expected_sources:
        raise ConfirmedPDFGenerationError
    base = _contained(workspace, (work_dir.relative_to(workspace) / "confirmed-v1").as_posix(), directory=True)
    pointer_path = _contained(base, "current.json")
    pointer_bytes = _bounded(pointer_path, _MAX_POINTER)
    pointer = _object(pointer_bytes)
    project_id = pointer.get("project_id")
    if (type(pointer.get("schema")) is not int or pointer["schema"] != 1
            or pointer.get("generation") != expected_generation or not _hex(project_id, _ID)):
        raise ConfirmedPDFGenerationError

    active = _contained(base, f"generations/{expected_generation}", directory=True)
    manifest_bytes = _bounded(_contained(active, "manifest.json"), _MAX_MANIFEST)
    if pointer.get("manifest_sha256") != _digest(manifest_bytes):
        raise ConfirmedPDFGenerationError
    manifest = _object(manifest_bytes)
    if (type(manifest.get("schema")) is not int or manifest["schema"] != 1
            or manifest.get("generation") != expected_generation or manifest.get("project_id") != project_id
            or manifest.get("host_run_id") != expected_host_run_id or manifest.get("database") != _DATABASE
            or manifest.get("output") != "output" or manifest.get("summary") != _SUMMARY
            or manifest.get("project_config_path") != str(project_config.resolve())
            or manifest.get("config_sha256") != _digest(_bounded(project_config, _MAX_MANIFEST))):
        raise ConfirmedPDFGenerationError

    files = manifest.get("files")
    if not isinstance(files, dict) or len(files) > _MAX_FILES or not {_DATABASE, *_REQUIRED.values()} <= files.keys():
        raise ConfirmedPDFGenerationError
    aliases: set[str] = set()
    captured: dict[str, bytes] = {}
    remaining = _MAX_TOTAL
    for rel, entry in files.items():
        if not isinstance(entry, dict) or not _hex(entry.get("sha256"), _SHA256):
            raise ConfirmedPDFGenerationError
        n = entry.get("size")
        if type(n) is not int or n < 0 or n > remaining or rel.casefold() in aliases:
            raise ConfirmedPDFGenerationError
        aliases.add(rel.casefold())
        remaining -= n
        path = _contained(active, rel)
        if rel in {_DATABASE, _SUMMARY, _TEXT_MANIFEST}:
            if rel != _DATABASE and n > _MAX_MANIFEST:
                raise ConfirmedPDFGenerationError
            data = _bounded(path, n)
            if len(data) != n or _digest(data) != entry["sha256"]:
                raise ConfirmedPDFGenerationError
            captured[rel] = data
        else:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                observed = 0
                while chunk := stream.read(min(1024 * 1024, n - observed + 1)):
                    observed += len(chunk)
                    if observed > n:
                        raise ConfirmedPDFGenerationError
                    digest.update(chunk)
            if observed != n or digest.hexdigest() != entry["sha256"]:
                raise ConfirmedPDFGenerationError

    sources = manifest.get("sources")
    if not isinstance(sources, list) or len(sources) > _MAX_SOURCES:
        raise ConfirmedPDFGenerationError
    pinned = set()
    inputs = set()
    for item in sources:
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) for k in (
            "file_path", "sha256", "source_url", "snapshot"
        )):
            raise ConfirmedPDFGenerationError
        snapshot = item["snapshot"]
        if (not snapshot.startswith("inputs/") or snapshot not in files
                or files[snapshot]["sha256"] != item["sha256"]):
            raise ConfirmedPDFGenerationError
        pinned.add((item["file_path"], item["sha256"], item["source_url"]))
        inputs.add(snapshot)
    if pinned != expected_sources:
        raise ConfirmedPDFGenerationError
    _check_delivery(active, project_id, files, captured, inputs, {digest for _, digest, _ in pinned})
    if _bounded(_contained(base, "current.json"), _MAX_POINTER) != pointer_bytes:
        raise ConfirmedPDFGenerationError
    # An uncheckpointed sqlite WAL database is not a standalone snapshot.
    db_bytes = captured[_DATABASE]
    if not db_bytes.startswith(b"SQLite format 3\x00") or db_bytes[18:20] != b"\x01\x01":
        raise ConfirmedPDFGenerationError
    return db_bytes, project_id


def _check_native_snapshot(db: sqlite3.Connection, document_ids: set[str]) -> None:
    """Do not project pending OCR, headers without native body, or an incomplete generation."""
    counts: dict[str, int] = {}
    for doc_id, digest, count, status in db.execute("SELECT doc_id,sha256,page_count,status FROM documents"):
        if (doc_id not in document_ids or doc_id in counts or digest != doc_id
                or type(count) is not int or count < 1 or status not in {"extracted", "extracted_no_data"}):
            raise ConfirmedPDFGenerationError
        counts[doc_id] = count
    if counts.keys() != document_ids:
        raise ConfirmedPDFGenerationError
    next_page = dict.fromkeys(document_ids, 1)
    for doc_id, page, method, state, needs_ocr, native, final, printable in db.execute(
        "SELECT doc_id,page_no,parse_method,ocr_status,needs_ocr,native_text,final_text,printable_chars "
        "FROM pages ORDER BY doc_id,page_no"
    ):
        if (type(page) is not int or page != next_page.get(doc_id) or page > counts[doc_id]
                or method != "native" or state != "not_needed" or type(needs_ocr) is not int or needs_ocr != 0
                or not isinstance(native, str) or not native.strip() or not isinstance(final, str) or not final.strip()
                or type(printable) is not int or printable < 1):
            raise ConfirmedPDFGenerationError
        next_page[doc_id] += 1
    if any(next_page[doc] != count + 1 for doc, count in counts.items()):
        raise ConfirmedPDFGenerationError


def open_confirmed_pdf_generation(
    *, workspace: Path, work_dir: Path, project_config: Path, expected_generation: str,
    expected_host_run_id: str, expected_sources: set[tuple[str, str, str]],
) -> sqlite3.Connection:
    """Use audited, bounded snapshot bytes, never reopen a verified DB by path.

    The reply and this workspace are local inputs from the admitted producer.
    File hashes are internal consistency pins, not signatures or trust admission.
    """
    try:
        db_bytes, project_id = _check_generation(
            workspace.resolve(), work_dir.absolute(), project_config,
            expected_generation, expected_host_run_id, expected_sources,
        )
        db = sqlite3.connect(":memory:")
        try:
            db.deserialize(db_bytes)
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            if not db.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='review_receipts'"
            ).fetchone() or db.execute(
                "SELECT project_id FROM project_identity WHERE singleton=1"
            ).fetchall() != [(project_id,)]:
                raise ConfirmedPDFGenerationError
            _check_native_snapshot(db, {digest for _, digest, _ in expected_sources})
            return db
        except BaseException:
            db.close()
            raise
    except (OSError, ValueError, RuntimeError, sqlite3.Error, csv.Error, AttributeError, KeyError, TypeError) as exc:
        raise ConfirmedPDFGenerationError("confirmed_generation_unavailable") from exc
