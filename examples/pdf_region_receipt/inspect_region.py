"""Read-only geometry control for one pinned, locally archived PDF. No OCR or text replacement."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import stat
import sys
import tempfile
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from urllib.parse import urlsplit

from omnicrawler.core.database_lease import pending_restore_path
from omnicrawler.core.models import CrawlRequest
from omnicrawler.pipeline_ops.pdf_region import extract_region
from omnicrawler.services.column_preview import _database_version
from omnicrawler.services.delivery_bundle import _run_receipt
from omnicrawler.services.delivery_views import load_unique_json
from omnicrawler.state.field_observations import field_instant
from omnicrawler.state.migrations import SCHEMA_VERSION

_MIB = 1024 * 1024
_FLAGS = {"ocr_executed": False, "source_authenticated": False, "text_replaced": False,
          "scope": "local_archive_geometry_only", "network_requests": 0}


class BlockedError(ValueError):
    pass


def require(condition, fault="receipt_mismatch"):
    if not condition:
        raise BlockedError(fault)


def sha(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def local(path: Path, cap: int = 0):
    info = path.lstat()
    require(not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT, "invalid_path")
    if cap:
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= cap, "invalid_file")
    else:
        require(stat.S_ISDIR(info.st_mode), "invalid_path")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read(path, cap, digest, pinned):
    require(local(path, cap) == pinned)
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as src:
        def check_opened():
            info = os.fstat(src.fileno())
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                    and (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) == pinned[:4])
            # fstat and path.stat can disagree on ctime on Windows. Path versions still include it.
            require(os.name == "nt" or info.st_ctime_ns == pinned[4])

        check_opened()
        data = src.read(cap + 1)
        check_opened()
    require(len(data) == pinned[2] and sha(data) == digest and local(path, cap) == pinned)
    return data


def _local_root(root):
    require(root.is_absolute() and len(root.parts) > 1 and not root.anchor.startswith(("//", "\\\\"))
            and all(p != ".." and ":" not in p for p in root.parts[1:]), "invalid_path")
    if sys.platform == "win32":
        import ctypes

        require(len(root.drive) == 2 and ctypes.windll.kernel32.GetDriveTypeW(root.anchor) in (2, 3, 6), "invalid_path")
    for p in (*reversed(root.parents), root):
        local(p)
    require(root.resolve(strict=True) == root)


@contextmanager
def _native_snapshot(root, blob):
    # The host's extract_region takes a path only. Never point it back into a mutable workspace.
    base = Path(os.environ.get("TMPDIR") or os.environ.get("TEMP") or os.environ.get("TMP")
                or ("/tmp" if os.name == "posix" else ""))
    _local_root(base)
    require(not base.is_relative_to(root), "private_storage_unavailable")
    if sys.platform == "win32":
        # CPython 3.13+ honors mkdir(mode=0700) with the current-user/administrators ACL.
        require(sys.version_info >= (3, 13), "private_storage_unavailable")
    else:
        parent = base.lstat()
        require(os.name == "posix" and parent.st_uid in (0, os.geteuid())
                and (not parent.st_mode & 0o022 or parent.st_mode & stat.S_ISVTX), "private_storage_unavailable")
    with tempfile.TemporaryDirectory(prefix="oc-region-", dir=base) as folder:
        directory = Path(folder)
        _local_root(directory)
        if os.name == "posix":
            meta = directory.lstat()
            require(stat.S_IMODE(meta.st_mode) == 0o700 and meta.st_uid == os.geteuid(), "private_storage_unavailable")
        path = directory / "snapshot.pdf"
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags, 0o600), "wb") as out:
            require(out.write(blob) == len(blob))
        if os.name == "posix":
            require(not path.lstat().st_mode & 0o077, "private_storage_unavailable")
        where, pinned, digest = local(directory), local(path, 8 * _MIB), sha(blob)

        def verify():
            require(local(directory) == where and read(path, 8 * _MIB, digest, pinned) == blob)

        def native(page, bounds):
            verify()
            value = extract_region(path, page, bounds)
            verify()
            return value

        yield native
        verify()


def _closed(database):
    require(not any(os.path.lexists(str(database) + tail) for tail in ("-journal", "-wal", "-shm")))
    require(not os.path.lexists(pending_restore_path(database)))


def _receipts(db, manifest, entry, pdf, run, digest):
    record, = db.execute("SELECT status,started_at,finished_at,summary_json FROM runs WHERE run_id=?", (run,))
    status, start, finished, raw = record
    summary = load_unique_json(raw)
    done, = db.execute("SELECT to_state,details_json,created_at FROM run_state_events "
                       "WHERE run_id=? AND reason='finish' LIMIT 2", (run,))
    require(_run_receipt(status, run, raw)["coverage"] != "partial" and status == summary["status"] == "succeeded"
            and summary["run_id"] == run and done[:2] == ("succeeded", raw))
    delivery = summary["pdf_delivery"]
    evidence = delivery["run_evidence"]
    require(delivery["path"] == str(manifest) and delivery["documents"] == 1 and delivery["missing_files"] == 0
            and evidence["source_receipts"] == evidence["verified_receipts"] == evidence["distinct_contents"] == 1
            and evidence["missing_receipts"] == 0 and evidence["evidence"] == "file_integrity_only")
    url, key, n = entry["source_url"], entry["request_fingerprint"], entry["size_bytes"]
    parts = urlsplit(url)
    require(parts.scheme in {"https", "file"} and (not parts.netloc if parts.scheme == "file" else parts.hostname)
            and not (parts.username or parts.password or parts.query or parts.fragment)
            and key == CrawlRequest(url).fingerprint and re.fullmatch("[a-f0-9]{64}", key)
            and entry["crawl_run_id"] == run and entry["current_run"] is True
            and entry["verification"] == "verified_file" and entry["file_path"] == str(pdf)
            and entry["filename"] == pdf.name and entry["content_type"] == "application/pdf"
            and entry["sha256"] == digest and type(n) is int and n == local(pdf, 8 * _MIB)[2])
    artifact, = db.execute("SELECT request_fingerprint,source_url,local_path,content_type,size_bytes,sha256,created_at "
                           "FROM run_artifacts WHERE run_id=? AND content_type='application/pdf' LIMIT 2", (run,))
    require(artifact == (key, url, str(pdf), "application/pdf", n, digest, entry["downloaded_at"]))
    row, = db.execute("SELECT url,final_url,status_code,content_type,size_bytes,content_sha256,raw_path,fetched_at "
                      "FROM responses WHERE run_id=? AND request_fingerprint=? LIMIT 2", (run, key))
    source = manifest.parents[2] / "raw" / f"{key}_{digest[:12]}.pdf"
    require(row[:7] == (url, url, 200, "application/pdf", n, digest, str(source)))
    stamps = [field_instant(v) for v in (start, row[7], artifact[-1], delivery["generated_at"], finished, done[2])]
    require(stamps == sorted(stamps) and stamps[-1] <= datetime.now(UTC))
    return source


def _pixels(bitmap):
    data = memoryview(bitmap.buffer).cast("B")
    length = bitmap.width * bitmap.n_channels
    return b"".join(bytes(data[i * bitmap.stride:i * bitmap.stride + length]) for i in range(bitmap.height))


def _geometry(root, blob, number, dpi):
    try:
        import pdfplumber
        import pypdfium2 as pdfium
        from pypdf import PdfReader
    except ImportError as exc:
        raise BlockedError("pdf_dependencies_unavailable") from exc
    reader = PdfReader(io.BytesIO(blob), strict=True)
    require(not reader.is_encrypted and 1 <= number <= len(reader.pages) <= 32, "unsupported_document")
    # A PDF point is not a pixel. The first profile supports fractional unrotated media boxes only.
    original = reader.pages[number - 1]
    require(original.rotation == 0 and float(original.user_unit) == 1.0, "unsupported_transform")
    with pdfplumber.open(io.BytesIO(blob)) as document:
        page = document.pages[number - 1]
        w, h = float(page.width), float(page.height)
        bounds = (0.0, 0.0, w, h)
        require(0 < w <= 1600 and 0 < h <= 1600 and page.rotation == 0 and tuple(page.bbox) == bounds
                and tuple(map(float, original.mediabox)) == tuple(map(float, original.cropbox)) == bounds,
                "unsupported_transform")
        require(len(page.images) == 1 and 0 < len(page.chars) <= 20000, "not_one_mixed_image")
        image = page.images[0]
        cols, rows = image["srcsize"]
        require(0 < cols <= 4096 and 0 < rows <= 4096 and cols * rows <= 8000000
                and not image.get("imagemask"), "image_limit")
        x0, y0, x1, y1 = (float(image[k]) for k in ("x0", "top", "x1", "bottom"))
        require(0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h, "unsupported_transform")
        scale = dpi // 72
        width, height = math.ceil(w * scale), math.ceil(h * scale)
        left, top = max(0, math.floor(x0 * scale) - 2 * scale), max(0, math.floor(y0 * scale) - 2 * scale)
        right, bottom = min(width, math.ceil(x1 * scale) + 2 * scale), min(height, math.ceil(y1 * scale) + 2 * scale)
        require(width * height <= 2500000 and (right-left) * (bottom-top) * 5 < width * height * 3, "pixel_limit")
        region = (left/scale, top/scale, min(w, right/scale), min(h, bottom/scale))
        require(not page.crop(region).chars, "native_overlap")
        native = (page.extract_text(layout=False) or "").strip()
    with _native_snapshot(root, blob) as original_text:
        require(native and original_text(number, bounds) == native and not original_text(number, region),
                "native_mismatch")
        with pdfium.PdfDocument(blob) as doc:
            require(len(doc) == len(reader.pages), "unsupported_transform")
            pg = doc[number - 1]
            require(pg.get_rotation() == 0 and all(abs(a-b) <= 0.001 for box in (pg.get_mediabox(), pg.get_cropbox())
                    for a, b in zip(bounds, box, strict=True)), "unsupported_transform")
            require(tuple(math.ceil(v * scale) for v in pg.get_size()) == (width, height), "unstable_extent")
            # PDFium crop order is L,B,R,T in points. Our public pixel box is L,T,R,B with exclusive ends.
            offsets = (left/scale, (height-bottom)/scale, (width-right)/scale, top/scale)
            full, part = pg.render(scale=scale), pg.render(scale=scale, crop=offsets)
            try:
                require((full.width, full.height) == (width, height) and part.n_channels == full.n_channels == 3
                        and (part.width, part.height) == (right-left, bottom-top), "unstable_extent")
                buf = memoryview(full.buffer).cast("B")
                control = b"".join(bytes(buf[y * full.stride + 3*left:y * full.stride + 3*right]) for y in range(top, bottom))
                crop = _pixels(part)
                require(control == crop and len(crop) == (right-left) * (bottom-top) * 3, "crop_disagrees")
                require(crop != crop[:3] * ((right-left) * (bottom-top)), "uniform_region")
            finally:
                part.close()
                full.close()
                pg.close()
        require(native == original_text(number, bounds), "native_mismatch")
    return {"page": number, "dpi": dpi, "media_points": bounds, "image_points": [x0, y0, x1, y1],
            "frame": "top_left_exclusive", "full_pixels": [width, height], "pixel_box": [left, top, right, bottom],
            "protected_native_sha256": sha(native.encode()), "crop_bgr_sha256": sha(crop),
            "crop_pixels": [right-left, bottom-top], "native_preserved": True, "matches_full_reference": True}


def inspect(workspace, run, filename, digest, manifest_sha, page, dpi=72):
    """Inspect a single closed application run without invoking the processor or accessing any origin."""
    with _archive(workspace, run, filename, digest, manifest_sha, page, dpi) as (blob, facts, _, _):
        result = _geometry(Path(workspace), blob, page, dpi)
    return {**_FLAGS, **result, "status": "geometry_checked", **facts}


@contextmanager
def _archive(workspace, run, filename, digest, manifest_sha, page, dpi):
    """One immutable PDF snapshot; check all three files and the closed database again on success."""
    stop = monotonic() + 15
    require(type(page) is int and 1 <= page <= 32 and type(dpi) is int and dpi in (72, 144)
            and re.fullmatch("[a-f0-9]{32}", run)
            and all(re.fullmatch("[a-f0-9]{64}", token) for token in (digest, manifest_sha))
            and re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,190}\.pdf", filename)
            and filename.endswith("_" + digest[:12] + ".pdf"), "invalid_selection")
    root = Path(workspace)
    _local_root(root)
    directory = root / "artifacts" / "pdf"
    manifest, pdf, database = directory / "source_manifest.jsonl", directory / filename, root / "state.sqlite3"
    dirs = {p: local(p) for p in (root, root / "raw", directory.parent, directory)}
    original = local(database, 128 * _MIB)
    _closed(database)
    version = _database_version(database)
    selected = {manifest: (65536, manifest_sha, local(manifest, 65536)),
                pdf: (8 * _MIB, digest, local(pdf, 8 * _MIB))}
    entry = load_unique_json(read(manifest, *selected[manifest]))
    key = entry["request_fingerprint"]
    require(re.fullmatch("[0-9a-f]{64}", key))
    source = root / "raw" / f"{key}_{digest[:12]}.pdf"
    selected[source] = (8 * _MIB, digest, local(source, 8 * _MIB))

    def verify():
        require(all(local(p) == previous for p, previous in dirs.items()))
        for path, proof in selected.items():
            read(path, *proof)
        require(all(local(p, cap) == stamp for p, (cap, _, stamp) in selected.items()))
        require(all(local(p) == previous for p, previous in dirs.items()))
        require(_database_version(database) == version and local(database, 128 * _MIB) == original)
        _closed(database)
        require(monotonic() < stop, "time_budget")

    with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 * _MIB)
        db.set_progress_handler(lambda: int(monotonic() > stop), 2500)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("BEGIN")
        require(db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION)
        require(source == _receipts(db, manifest, entry, pdf, run, digest))
        require(all(local(p, cap) == stamp for p, (cap, _, stamp) in selected.items()))
        blob = read(source, *selected[source])
        require(blob.startswith(b"%PDF-") and read(pdf, *selected[pdf]) == blob)
        require(monotonic() < stop, "time_budget")
        facts = {"run": run, "pdf_sha256": digest, "manifest_sha256": manifest_sha,
                 "observation": "digest_pinned_snapshot", "claims_current_workspace": False,
                 "request_fingerprint": entry["request_fingerprint"]}
        yield blob, facts, stop, verify
    verify()


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for option in ("workspace", "run", "filename", "sha256", "manifest-sha256"):
        parser.add_argument("--" + option, required=True)
    parser.add_argument("--page", required=True, type=int)
    parser.add_argument("--dpi", type=int, default=72, choices=[72, 144])
    options = [arg.partition("=")[0] for arg in sys.argv[1:] if arg.startswith("--")]
    if len(options) != len(set(options)):
        parser.error("each selector must appear only once")
    args = parser.parse_args()
    try:
        output = inspect(args.workspace, args.run, args.filename, args.sha256, args.manifest_sha256, args.page, args.dpi)
    except Exception as exc:  # noqa: BLE001 - never echo paths, document contents or underlying parser errors.
        reason = str(exc) if isinstance(exc, BlockedError) else "unsupported_or_detached"
        print(json.dumps({**_FLAGS, "status": "needs_review", "reason": reason}))
        return 2
    print(json.dumps(output, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
