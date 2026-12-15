"""Offline Linux example: use only an artificial PDF and an explicitly supported local build."""
from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import inspect_region as receipt
import ocr_crop as ocr
import test_inspect_region as sample

SCRIPT = Path(__file__).with_name("ocr_crop.py")
BOX = (180, 432, 660, 544)


def mixed_pdf(*, rotate=0, extra=b"", shift=0):
    """One lossless 1-bit label and two unrelated, searchable PDF strings."""
    # Original synthetic "TOTAL 247" label. Pillow 11.1/dejavu sans 56, anchor mm (240,56),
    # L white 480x112, black text converted to mode 1 without dithering, then zlib level 9.
    # Keep only compressed pixels so the test needs neither the font nor an image library.
    raster = base64.b64decode(
        b"eNrt1j1yhCAUB3AcCtLZpuMa6bhWqrCOF8ObcARLCgby3hNRNxExKTKZ4T+zLiv8dhc/HsbY0tLS0tLS8q8z86/72KV6"
        b"MMYkbHWABtNOxrh8zwy7Y7TYR60zG5YX2LlfrWGiynrG+mfLGL6bS+uEE8mKbD867CarTiYcYPQsAwCcq82Wx8diobtk"
        b"rYrds+2j0fDrlxZGmWTH1apodQwvdLB1wT6Io52yhZ+rsgP1kx12VkX/SjYWLKeBaIfpYN0bWlNnx9tW0IEiaw52fkc7"
        b"FGzYLLcHa90NK35ldbbQnMjykoUbwPdoQz8f7Hhp/d6qPNQki3+rwvre7SxM4Y6VOztA3z0rs+1gCmixu8I66bOFW5q+"
        b"qtqqzXpxz84K3lcLexRaJyttyNb1cAffsRo+JjvLZE9LzvG6sjsLRczGa5uvZ8tYtnBZ3bV8tVDE4CMrlKujNTvb/dxi"
        b"tU82VtUruMunZL1Yramz42YdXU14rMo21+cRR/L19CY7FG1eF3COyVpVZ/N6JDZrdJ3N6yC2NV9Pb7K8aNf1l9rJDpUW"
        b"132yPR5wRgv9sqW6W7T4vIHj/Hc2lG2gx5HFupsWn6/iUqxg+2TPS875c11LS0tLS0tLyx/lE8v1Ze8="
    )
    page = (b"BT /F1 18 Tf 70 704 Td (NATIVE STATUS OPEN) Tj ET\n"
            b"q 240 0 0 56 90 520 cm /ImA Do Q\n"
            b"BT /F1 18 Tf 70 170 Td (NATIVE VALUE 940) Tj ET\n" + extra)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /CropBox [{shift} 0 612 792] "
         f"/Rotate {rotate} /Resources << /Font << /F1 4 0 R >> /XObject << /ImA 5 0 R >> >> "
         "/Contents 6 0 R >>").encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (b"<< /Type /XObject /Subtype /Image /Width 480 /Height 112 /ColorSpace /DeviceGray "
         b"/BitsPerComponent 1 /Filter /FlateDecode /Length %d >>\nstream\n" % len(raster)
         + raster + b"\nendstream"),
        b"<< /Length %d >>\nstream\n" % len(page) + page + b"endstream",
    ]
    doc, offsets = b"%PDF-1.4\n", []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(doc))
        doc += b"%d 0 obj\n" % index + obj + b"\nendobj\n"
    xref = len(doc)
    doc += b"xref\n0 7\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % pos for pos in offsets)
    return doc + b"trailer\n<< /Size 7 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % xref


def import_pdf(folder, **options) -> tuple[Path, str, str, str, str, int]:
    # Swap only the test input builder, never the acquisition service, parser or renderer.
    with patch.object(sample, "fixture", return_value=mixed_pdf(**options)):
        return sample.capture(folder)


def command(args):
    work, run, name, digest, manifest, page = args
    return [sys.executable, "-B", str(SCRIPT), "--workspace", str(work), "--run", run,
            "--filename", name, "--sha256", digest, "--manifest-sha256", manifest,
            "--page", str(page), "--box", *map(str, BOX)]


def invoke(cli, code=0):
    proc = subprocess.run(cli, capture_output=True, check=False, timeout=24)
    if proc.returncode != code:
        raise AssertionError((proc.returncode, proc.stdout[:200], proc.stderr[:200]))
    return json.loads(proc.stdout)


class CropDiagnosticContract(unittest.TestCase):
    def test_nonempty_pipe_buffer_only_accepts_the_known_poppler_cache_diagnostic(self):
        warning = ocr._CACHE + b"\n"
        self.assertTrue(ocr._allowed_stderr("pdftoppm", bytearray(warning)))
        self.assertTrue(ocr._allowed_stderr("pdftotext", bytearray(warning * 2)))
        self.assertTrue(ocr._allowed_stderr("tesseract", bytearray()))
        self.assertFalse(ocr._allowed_stderr("tesseract", bytearray(warning)))
        self.assertFalse(ocr._allowed_stderr("pdftoppm", bytearray(warning + b"unexpected\n")))
        self.assertFalse(ocr._allowed_stderr("pdftotext", bytearray(b"unexpected\n")))


class BboxContract(unittest.TestCase):
    # Controlled Poppler responses, not a claim that the installed tool emits unsupported tags.
    word = b'<word xMin="120" yMin="240" xMax="150" yMax="250">NOTE</word>'
    good = (b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
            b'"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd">'
            b'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>Sample</title>'
            b'<meta name="Author" content="Local"/></head><body><doc>'
            b'<page width="612.000000" height="792.000000">'
            b'<word xMin="70" yMin="75" xMax="135" yMax="91">NATIVE</word>'
            b'</page></doc></body></html>\n')

    @staticmethod
    def observe(raw):
        with patch.object(ocr, "_run", return_value=raw):
            return ocr._native(b"synthetic", [], [1224, 1584], BOX, ocr.monotonic()+1)

    def test_generated_head_and_direct_overlap(self):
        self.assertEqual(self.observe(self.good), receipt.sha(self.good))
        with self.assertRaisesRegex(receipt.BlockedError, "native_overlap"):
            self.observe(self.good.replace(b"</page>", self.word + b"</page>"))

    def test_unknown_xhtml_cannot_hide_native_text(self):
        unknown = [
            self.good.replace(b"</page>", extra + b"</page>") for extra in (
                b"<line>" + self.word + b"</line>", b"<span>NOTE</span>", b"NOTE",
                self.word.replace(b"<word ", b'<word xmlns="urn:unknown" '),
            )
        ]
        unknown += [
            self.good.replace(b"NATIVE", b"NATIVE<span>NOTE</span>"),
            self.good.replace(b"<doc>", b"<doc>NOTE"),
            self.good.replace(b"</body>", b"<doc/></body>"),
            self.good.replace(b"</html>", b"<body/></html>"),
            self.good.replace(b"</head>", b"<title>again</title></head>"),
            self.good.replace(b"</head>", b"<custom>NOTE</custom></head>"),
            self.good.replace(b"Author", b"Unknown"),
            self.good.replace(b'<word ', b'<word hidden="true" '),
            self.good.replace(b"1999/xhtml", b"unknown"),
            self.good.replace(b"Transitional//EN", b"Unrecognized//EN"),
        ]
        for index, raw in enumerate(unknown):
            with self.subTest(index=index), self.assertRaisesRegex(receipt.BlockedError, "unsupported_text"):
                self.observe(raw)


@unittest.skipUnless(sys.platform == "linux", "Linux reference only")
class CropConsumer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            ocr._tools()
        except (OSError, ValueError) as exc:
            raise unittest.SkipTest("requires the documented pinned Linux tools") from exc

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        cm = patch.dict(os.environ, {key: str(self.root / "install")
                                     for key in ("OMNICRAWL_INSTALL_ROOT", "LOCALAPPDATA", "XDG_DATA_HOME")})
        cm.start()
        self.addCleanup(cm.stop)

    def test_real_command_local_archive_and_unchanged_text(self):
        args = import_pdf(self.root)
        cli = command(args)
        before = sample.state(self.root)
        self.assertNotIn(b"TOTAL 247", mixed_pdf())
        preview = invoke(cli)
        self.assertFalse(preview["ocr_executed"])
        self.assertNotIn("text", preview)
        self.assertEqual(preview["pixel_box"], list(BOX))
        self.assertEqual(preview["full_pixels"], [1224, 1584])
        self.assertEqual(preview["crop_pixels"], [480, 112])
        self.assertEqual(preview["pgm_bytes"], 53775)
        approved = ["--approve-local-ocr", "--approval-sha256", preview["approval_sha256"]]
        result = invoke(cli + approved)
        self.assertEqual(result["status"], "local_crop_ocr")
        self.assertEqual(result["engine"], "tesseract 5.5.0 eng")
        self.assertEqual(result["text"], "TOTAL 247")
        self.assertEqual(result["pgm_sha256"], preview["pgm_sha256"])
        self.assertEqual(result["protected_native_sha256"], preview["protected_native_sha256"])
        self.assertFalse(result["text_replaced"])
        self.assertNotIn("NATIVE", str(result))
        self.assertNotIn(str(self.root), str(result))
        self.assertEqual(sample.state(self.root), before)
        for tail in (approved[:1], approved[1:], approved[:-1] + ["0"*64]):
            denied = invoke(cli + tail, 2)
            self.assertNotIn("text", denied)
            self.assertEqual(denied["status"], "needs_review")
        self.assertEqual(sample.state(self.root), before)

    def test_only_pgm_reaches_the_engine(self):
        args = import_pdf(self.root)
        before = sample.state(self.root)
        with patch.dict(os.environ, {"TESSDATA_PREFIX": "/untrusted", "PATH": "/untrusted",
                                     "LANG": "untrusted", "LD_LIBRARY_PATH": "/untrusted"}), \
                patch.object(ocr, "_run", wraps=ocr._run) as wire, \
                patch.object(subprocess, "Popen", wraps=subprocess.Popen) as launched:
            preview = ocr.observe(*args, BOX)
            self.assertNotIn("tesseract", [c.args[0] for c in wire.call_args_list])
            answer = ocr.observe(*args, BOX, approve=True, approval=preview["approval_sha256"])
        self.assertEqual(answer["text"], "TOTAL 247")
        only, = [c for c in wire.call_args_list if c.args[0] == "tesseract"]
        body = only.args[2]
        self.assertEqual(body[:15], b"P5\n480 112\n255\n")
        self.assertEqual(len(body), 53775)
        self.assertEqual(receipt.sha(body), answer["pgm_sha256"])
        self.assertEqual(receipt.sha(body[15:]), answer["raster_sha256"])
        for child in launched.call_args_list:
            self.assertIs(child.kwargs["shell"], False)
            self.assertEqual(child.kwargs["cwd"], "/")
            self.assertNotIn("/untrusted", str(child.kwargs["env"]))
            self.assertNotIn(str(self.root), str(child))
            self.assertIn(child.args[0][0], ocr._PINS)
        self.assertEqual(sample.state(self.root), before)

    def test_same_document_different_selection_or_run_cannot_reuse_approval(self):
        args = import_pdf(self.root)
        preview = ocr.observe(*args, BOX)
        self.assertEqual(preview["pdf_sha256"], receipt.sha(mixed_pdf()))
        sub = self.root / "independent"
        sub.mkdir()
        other = import_pdf(sub)
        cases = [(other, BOX), (args, (179,432,659,544))]
        with patch.object(ocr, "_run", wraps=ocr._run) as wire:
            for selected, rect in cases:
                with self.subTest(rect=rect), self.assertRaisesRegex(receipt.BlockedError, "approval_mismatch"):
                    ocr.observe(*selected, rect, approve=True, approval=preview["approval_sha256"])
            self.assertNotIn("tesseract", [c.args[0] for c in wire.call_args_list])

    def test_invalid_archive_or_selector_does_not_start_a_child(self):
        args = import_pdf(self.root)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("started a child")):
            for index, value in ((0, self.root / ".."), (1,"0"*32), (2,"../x.pdf"), (3,"0"*64),
                                 (4,"2"*64), (5, False)):
                selection = list(args)
                selection[index] = value
                with self.subTest(index=index), self.assertRaises((ValueError, OSError)):
                    work, run, name, digest, manifest, page = selection
                    ocr.observe(work, run, name, digest, manifest, page, BOX)
            for rect in ((0,0,1224,1584), (0,0,3000,1000), (-1,0,5,20), (1,1,0,0), (True,0,4,7)):
                with self.subTest(rect=rect), self.assertRaisesRegex(receipt.BlockedError, "bad_box"):
                    ocr.observe(*args, rect)
            for approved, token in ((True,None),(False,"0"*64),(1,"0"*64),(True,"XYZ")):
                with self.assertRaisesRegex(receipt.BlockedError, "approval_required"):
                    ocr.observe(*args, BOX, approve=approved, approval=token)
            with patch.dict(ocr._PINS, {"/usr/bin/tesseract":"4"*64}), self.assertRaises(receipt.BlockedError):
                ocr.observe(*args, BOX)
            (args[0] / "artifacts/pdf" / args[2]).write_bytes(b"not delivered")
            with self.assertRaises(receipt.BlockedError):
                ocr.observe(*args, BOX)

    def test_reject_rotation_offset_overlap_and_blank(self):
        cases: list[tuple[dict[str, object], tuple[int, ...], str]] = [
            ({"rotate":90}, BOX, "unsupported_rotation"),
            ({"shift":12}, BOX, "unsupported_extent"),
            ({"extra":b"BT /F1 14 Tf 100 540 Td (Native field) Tj ET\n"}, BOX, "native_overlap"),
            ({},(0,800,100,850),"uniform_crop"),
            ({},(1220,432,1280,544),"bad_box"),
        ]
        with patch.object(ocr, "_run", wraps=ocr._run) as wire:
            for index, (config, rect, reason) in enumerate(cases):
                sub = self.root / str(index)
                sub.mkdir()
                args = import_pdf(sub, **config)
                with self.subTest(case=index), self.assertRaisesRegex(receipt.BlockedError, reason):
                    ocr.observe(*args, rect, approve=True, approval="0"*64)
            self.assertNotIn("tesseract", [c.args[0] for c in wire.call_args_list])

    def test_receipt_changed_before_start_and_after_result(self):
        args = import_pdf(self.root)
        key = ocr.observe(*args, BOX)["approval_sha256"]
        run = ocr._run
        for intervene_at in ("pdftoppm", "tesseract"):
            seen: list[str] = []
            def changed(tool, *rest, when=intervene_at, calls=seen):
                if tool == "tesseract":
                    calls.append(tool)
                data = run(tool, *rest)
                if tool == when:
                    sample._rewrite_and_restore(args[0] / "artifacts/pdf" / args[2])
                return data

            with self.subTest(at=intervene_at), patch.object(ocr, "_run", side_effect=changed), \
                    self.assertRaises(receipt.BlockedError):
                ocr.observe(*args, BOX, approve=True, approval=key)
            self.assertEqual(len(seen), int(intervene_at == "tesseract"))

    def test_oversize_malformed_or_late_output_never_becomes_text(self):
        args = import_pdf(self.root)
        run = ocr._run
        with self.assertRaisesRegex(receipt.BlockedError, "tool_output_limit"):
            run("pdfinfo", ["-box","-"], mixed_pdf(), 12, ocr.monotonic()+2)
        with patch.object(subprocess, "Popen", side_effect=AssertionError("late")), \
                self.assertRaisesRegex(receipt.BlockedError, "time_budget"):
            run("pdfinfo", ["-box","-"], mixed_pdf(), 12, ocr.monotonic()-1)
        def broken(tool, *rest):
            if tool == "pdftoppm":
                return b"P5\n480 112\n255\n\xff"
            return run(tool, *rest)

        with patch.object(ocr, "_run", side_effect=broken), self.assertRaisesRegex(
                receipt.BlockedError, "malformed_crop"):
            ocr.observe(*args, BOX)

    def test_duplicate_arguments_do_not_change_the_approved_window(self):
        cli = command(import_pdf(self.root))
        with patch.object(sys, "argv", [*cli[2:], "--page=2"]), patch("sys.stderr"), \
                patch.object(ocr, "observe", side_effect=AssertionError("duplicate")), self.assertRaises(SystemExit):
            ocr.main()


if __name__ == "__main__":
    unittest.main()
