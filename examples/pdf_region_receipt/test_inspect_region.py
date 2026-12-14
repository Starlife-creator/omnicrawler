"""Self-contained synthetic receipt controls. The positive rendering tests require the project's PDF extra."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zlib
from contextlib import closing
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

import inspect_region as check

from omnicrawler.services.application_service import ApplicationService

HAS_PDF = all(find_spec(module) for module in ("pdfplumber", "pypdfium2", "pypdf"))


def fixture(*, rotate=0, offset=0, conflict=False, unit=1, width="595.275", height="841.875"):
    # Fractional media box, a small RGB image and protected native text. No third-party writer.
    b = b"%PDF-1.7\n"
    offsets = [0]

    def add(obj):
        nonlocal b
        offsets.append(len(b))
        b += f"{len(offsets)-1} 0 obj\n".encode() + obj + b"\nendobj\n"

    add(b"<< /Type /Catalog /Pages 2 0 R >>")
    add(b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>")
    add((f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] /Rotate {rotate} /UserUnit {unit} "
         f"/CropBox [{offset} 0 {width} {height}] /Resources << /XObject << /Im1 5 0 R >> "
         "/Font << /F1 6 0 R >> >> /Contents 4 0 R >>").encode())
    stream = b"q 493.5 0 0 104.2 50.9 695.675 cm /Im1 Do Q\nBT /F1 13 Tf 47 625 Td (Retain authorized version 21) Tj ET\n"
    if conflict:
        stream += b"BT /F1 11 Tf 76 740 Td (Original field) Tj ET\n"
    add(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream")
    img = zlib.compress(bytes([16, 95, 121, 76, 192, 213, 245, 231, 200] * 12))
    add(b"<< /Type /XObject /Subtype /Image /Width 9 /Height 4 /ColorSpace /DeviceRGB /BitsPerComponent 8 "
        + f"/Filter /FlateDecode /Length {len(img)} >>\nstream\n".encode()+img+b"\nendstream")
    add(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    xref = len(b)
    b += b"xref\n0 7\n0000000000 65535 f \n" + b"".join(f"{i:010} 00000 n \n".encode() for i in offsets[1:])
    return b + f"trailer\n<< /Root 1 0 R /Size 7 >>\nstartxref\n{xref}\n%%EOF\n".encode()


def capture(root, **options) -> tuple[Path, str, str, str, str, int]:
    task, src = root / "job.yaml", root / "notice.pdf"
    src.write_bytes(fixture(**options))
    digest = check.sha(src.read_bytes())
    task.write_text(json.dumps({
        "project": {"name": "Geometry", "workspace": "work", "root": ".", "task_id": "roi-test"},
        "source": {"kind": "file", "local_files": [src.name]},
        "download": {"enabled": True, "verified_pdf_manifest": True, "extensions": [".pdf"]},
        "ai": {"mode": "disabled"}, "plugins": {"paths": [], "enabled_market_plugins": []},
        "incremental": {"archive_raw": True}, "processors": {"pdf": {"enabled": False}},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False},
    }), encoding="utf-8")
    result = ApplicationService(task).run()
    if result["status"] != "succeeded" or result["records"] != 0 or result["responses"] != 1:
        raise ValueError("incorrect acquisition result")
    src.unlink()
    manifest = Path(result["pdf_delivery"]["path"]).read_bytes()
    entry = json.loads(manifest)
    return root / "work", result["run_id"], entry["filename"], digest, check.sha(manifest), 1


def state(root):
    return {str(p.relative_to(root)): (check.sha(p.read_bytes()), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


class Receipt(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        for key in ("OMNICRAWL_INSTALL_ROOT", "LOCALAPPDATA", "XDG_DATA_HOME"):
            cm = patch.dict(os.environ, {key: str(self.root / "install")})
            cm.start()
            self.addCleanup(cm.stop)

    def test_bad_selection_does_not_render(self):
        args = capture(self.root)
        before = state(self.root)
        invalid = ((0, self.root / ".."), (1, "0" * 32), (2, "../other.pdf"), (3, "9" * 64),
                   (4, "5" * 64), (5, 0), (5, 33), (5, True))
        with patch.object(check, "_geometry", side_effect=AssertionError("unapproved")):
            for i, value in invalid:
                with self.subTest(i=i, value=value), self.assertRaises((ValueError, OSError)):
                    selected = list(args)
                    selected[i] = value
                    check.inspect(selected[0], selected[1], selected[2], selected[3], selected[4], selected[5])
            with self.assertRaises(check.BlockedError):
                check.inspect(*args, dpi=300)
        self.assertEqual(state(self.root), before)

    def test_receipt_must_match_physical_files(self):
        args = capture(self.root)
        ws, run, filename, *_ = args
        pdf = ws / "artifacts/pdf" / filename
        raw, = (ws / "raw").glob("*.pdf")
        for target in (raw, pdf):
            original = target.read_bytes()
            target.write_bytes(original + b"\n")
            with self.assertRaises(check.BlockedError):
                check.inspect(*args)
            target.write_bytes(original)
        manifest = pdf.with_name("source_manifest.jsonl")
        original = manifest.read_bytes()
        entry = json.loads(original)
        manifest.write_bytes(json.dumps({**entry, "current_run": False}).encode())
        with self.assertRaises(check.BlockedError):
            check.inspect(*args[:4], check.sha(manifest.read_bytes()), 1)
        manifest.write_bytes(original)
        with closing(sqlite3.connect(ws / "state.sqlite3")) as db, db:
            db.execute("UPDATE runs SET status='cancelled' WHERE run_id=?", (run,))
        with self.assertRaises(check.BlockedError):
            check.inspect(*args)

    def test_command_and_unchanged_workspace(self):
        root, run, filename, digest, manifest, page = capture(self.root)
        before = state(root)
        proc = subprocess.run([sys.executable, "-B", check.__file__, "--workspace", str(root), "--run", run,
                               "--filename", filename, "--sha256", digest, "--manifest-sha256", manifest,
                               "--page", str(page)], timeout=30, capture_output=True, check=False)
        result = json.loads(proc.stdout)
        self.assertNotIn("Retain", str(result))
        self.assertFalse(result["ocr_executed"])
        self.assertEqual(state(root), before)
        if HAS_PDF:
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(result["pixel_box"], [48, 40, 547, 149])
            self.assertTrue(result["matches_full_reference"] and result["native_preserved"])
            self.assertEqual(result["observation"], "digest_pinned_snapshot")
            self.assertFalse(result["claims_current_workspace"])
        else:
            self.assertEqual((proc.returncode, result["reason"]), (2, "pdf_dependencies_unavailable"))
            self.assertNotIn("crop_bgr_sha256", result)

    @unittest.skipUnless(HAS_PDF, "requires the PDF extra")
    def test_fractional_page_two_dpi(self):
        args = capture(self.root)
        before = state(self.root)
        a, b = check.inspect(*args), check.inspect(*args, dpi=144)
        self.assertEqual((a["full_pixels"], b["full_pixels"]), ([596, 842], [1191, 1684]))
        self.assertEqual((a["crop_pixels"], b["crop_pixels"]), ([499, 109], [996, 217]))
        self.assertEqual(a["protected_native_sha256"], check.sha(b"Retain authorized version 21"))
        self.assertEqual(a["protected_native_sha256"], b["protected_native_sha256"])
        self.assertTrue(a["matches_full_reference"] and b["matches_full_reference"])
        self.assertEqual(before, state(self.root))

    @unittest.skipUnless(HAS_PDF, "requires the PDF extra")
    def test_unproved_page_is_not_an_ocr_job(self):
        controls: list[tuple[dict[str, object], str]] = [
            ({"conflict": True}, "native_overlap"), ({"rotate": 90}, "unsupported_transform"),
            ({"unit": 2}, "unsupported_transform"), ({"offset": 12}, "unsupported_transform"),
            ({"width": "1500", "height": "1500"}, "pixel_limit"),
        ]
        for index, (options, reason) in enumerate(controls):
            with self.subTest(options=options):
                sub = self.root / f"control-{index}"
                sub.mkdir()
                args = capture(sub, **options)
                before = state(sub)
                with self.assertRaisesRegex(check.BlockedError, reason):
                    check.inspect(*args, dpi=144)
                self.assertEqual(before, state(sub))

    @unittest.skipUnless(HAS_PDF, "requires the PDF extra")
    def test_receipt_changed_during_geometry(self):
        args = capture(self.root)
        original = check._geometry

        def intervene(*values):
            result = original(*values)
            (args[0] / "artifacts/pdf" / args[2]).write_bytes(b"changed")
            return result

        with patch.object(check, "_geometry", side_effect=intervene), self.assertRaises(check.BlockedError):
            check.inspect(*args)

    def test_private_snapshot_cleanup_on_exception(self):
        seen: list[Path] = []
        body = fixture()

        def abort(path, *_args):
            self.assertFalse(path.is_relative_to(self.root))
            self.assertEqual(path.read_bytes(), body)
            if os.name == "posix":
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                self.assertFalse(path.stat().st_mode & 0o077)
            seen.append(path)
            raise RuntimeError("stop reader")

        with patch.object(check, "extract_region", side_effect=abort), self.assertRaises(RuntimeError), \
                check._native_snapshot(self.root, body) as region:
            region(1, (0, 0, 40, 40))
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].parent.exists())

    def test_scratch_inside_selected_workspace_is_refused(self):
        with patch.dict(os.environ, {"TMPDIR": str(self.root)}), self.assertRaises(check.BlockedError), \
                check._native_snapshot(self.root, fixture()):
            self.fail("unapproved scratch")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_duplicate_pin_cannot_replace_selection(self):
        with patch.object(check, "inspect", side_effect=AssertionError("selection used")), \
                patch.object(sys, "argv", ["inspect_region.py", "--sha256=one", "--sha256", "two"]), \
                patch("sys.stderr"), self.assertRaises(SystemExit) as result:
            check.main()
        self.assertEqual(result.exception.code, 2)

    def test_rewrite_restored_before_receipt_check_finishes(self):
        args = capture(self.root)
        folder = args[0] / "artifacts/pdf"
        raw, = (args[0] / "raw").glob("*.pdf")
        validate = check._receipts
        for touched in (folder / args[2], raw, folder / "source_manifest.jsonl"):
            def intervene(*values, path=touched):
                result = validate(*values)
                _rewrite_and_restore(path)
                return result

            with self.subTest(name=touched.suffix), patch.object(check, "_receipts", side_effect=intervene), \
                    patch.object(check, "_geometry", side_effect=AssertionError("mixed input")), \
                    self.assertRaises(check.BlockedError):
                check.inspect(*args)

    @unittest.skipUnless(HAS_PDF, "requires the PDF extra")
    def test_original_restored_during_native_read(self):
        args = capture(self.root)
        prove_original_not_reopened(self, args)


def _rewrite_and_restore(path):
    before, meta = path.read_bytes(), path.stat()
    path.write_bytes(before + b"\n")
    path.write_bytes(before)
    os.utime(path, ns=(meta.st_atime_ns, meta.st_mtime_ns - 2_000_000_000))


def prove_original_not_reopened(case, args):
    original = args[0] / "artifacts/pdf" / args[2]
    body, start = original.read_bytes(), original.stat()
    native = check.extract_region
    observed: list[Path] = []

    def during(path, *request):
        if not observed:
            original.write_bytes(body + b"\n")
        try:
            observed.append(path)
            case.assertFalse(path.is_relative_to(args[0]))
            case.assertEqual(path.read_bytes(), body)
            return native(path, *request)
        finally:
            if len(observed) == 1:
                original.write_bytes(body)
                os.utime(original, ns=(start.st_atime_ns, start.st_mtime_ns - 2_000_000_000))

    with patch.object(check, "extract_region", side_effect=during), case.assertRaises(check.BlockedError):
        check.inspect(*args)
    case.assertEqual(len(observed), 3)
    case.assertEqual(len(set(observed)), 1)
    case.assertFalse(observed[0].parent.exists())
    case.assertEqual(original.read_bytes(), body)


if __name__ == "__main__":
    unittest.main()
