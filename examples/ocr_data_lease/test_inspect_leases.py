"""Synthetic only. Native checks require the exact local pins and a second, explicit opt-in."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from time import monotonic
from unittest.mock import patch

_FOLDER = Path(__file__).resolve().parent
sys.path.insert(0, str(_FOLDER))
import inspect_leases as trial

_RAW = '["2048","3264"]'


def _cli(*args, expected=0):
    proc = subprocess.run([sys.executable, "-I", "-B", str(_FOLDER / "inspect_leases.py"), *args],
                          capture_output=True, timeout=25, check=False)
    if proc.returncode != expected or len(proc.stdout) > 4096 or proc.stderr:
        raise AssertionError((proc.returncode, len(proc.stdout), len(proc.stderr)))
    return json.loads(proc.stdout)


class Selection(unittest.TestCase):
    def test_no_approval_no_tools(self):
        with patch.object(trial, "_snapshot", side_effect=AssertionError), \
                patch.object(trial, "_run", side_effect=AssertionError):
            result = trial.preview(_RAW)
            self.assertFalse(result["ocr_executed"])
            self.assertFalse(result["plan"]["market_verified"])
            self.assertEqual(result["plan"]["model_bytes"], 4113088)
            self.assertEqual(len(result["approval_sha256"]), 64)
            for raw, digest in ((_RAW, "f" * 64), ('["3264","2048"]', result["approval_sha256"])):
                with self.assertRaisesRegex(trial.BlockedError, "approval_mismatch"):
                    trial.run(raw, digest)

    def test_cli_no_download_and_no_unbound_execution(self):
        result = _cli("--samples", _RAW)
        self.assertIn(result["status"], ("preview", "unsupported"))
        self.assertFalse(result["ocr_executed"])
        for suffix in (["--approve-local-ocr"], ["--samples", _RAW],
                       ["--approve-local-ocr", "--approval-sha256", "x"]):
            rejected = _cli("--samples", _RAW, *suffix, expected=2)
            self.assertEqual(rejected["status"], "refused")
            self.assertNotIn("observations", rejected)

    def test_only_two_bounded_distinct_synthetic_cards(self):
        for raw in ('{}', '[]', '["2048"]', '[2048,3264]', '["2048","2048"]', '[false,"3264"]',
                    '["2048","3264","4261"]', '["2048","another"]', '["2048",["3264"]]', " " * 65 + _RAW):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                trial.preview(raw)
        self.assertEqual(len({trial.sha(trial._pgm(v)) for v in trial._CODES}), 3)
        self.assertTrue(all(len(trial._pgm(v)) == 21215 for v in trial._CODES))

    def test_unsupported_system_is_not_a_run(self):
        with patch.object(sys, "platform", "win32"), patch.object(trial, "_snapshot", side_effect=AssertionError):
            preview = trial.preview(_RAW)
            self.assertEqual(preview["status"], "unsupported")
            with self.assertRaises(trial.BlockedError):
                trial.run(_RAW, preview["approval_sha256"])

    def test_deadline_and_expected_output(self):
        sample = trial.preview(_RAW)["plan"]["samples"][0]
        alias = Path("/placeholder/example.traineddata")
        with patch.object(subprocess, "Popen", side_effect=AssertionError), \
                self.assertRaisesRegex(trial.BlockedError, "time_budget"):
            trial._invoke(alias, sample, monotonic() - 1, trial._pgm("2048"))
        for wrong in (b"", b"3264\n", b"2048\n2048\n"):
            with patch.object(trial, "_run", return_value=wrong), self.assertRaises(trial.BlockedError):
                trial._invoke(alias, sample, monotonic() + 1, trial._pgm("2048"))

    @unittest.skipUnless(sys.platform == "linux", "Linux file identity controls")
    def test_links_writable_asset_and_untrusted_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            src = root / "fixture"
            src.write_bytes(b"test")
            alias = root / "alias"
            alias.symlink_to(src)
            for candidate in (src, alias):
                with self.assertRaises(trial.BlockedError):
                    trial._system(candidate, 4)
            shortcut = root / "folder"
            shortcut.symlink_to(root, target_is_directory=True)
            with patch.dict(os.environ, {"TMPDIR": str(shortcut)}), \
                    patch.object(trial, "_system", side_effect=AssertionError), \
                    self.assertRaises(trial.BlockedError), trial._snapshot():
                self.fail("directory link accepted")


def _pair(folder):
    folder.mkdir(mode=0o700)
    for name, code in (("A.pgm", "2048"), ("B.pgm", "4261")):
        (folder / name).write_bytes(trial._pgm(code))
        (folder / name).chmod(0o600)
    return str(folder), trial.sha(trial._pgm("2048")), trial.sha(trial._pgm("4261"))


@unittest.skipUnless(sys.platform == "linux", "Linux local files only")
class LocalSelection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {"TMPDIR": str(self.root)}))
        self.folder = self.root / "pair"
        self.spec = _pair(self.folder)
        self.a = self.folder / "A.pgm"
        self.b = self.folder / "B.pgm"

    def test_preview_has_no_ocr_or_output_and_binds_local_identity(self):
        other = _pair(self.root / "copy")
        with patch.object(trial, "_snapshot", side_effect=AssertionError), \
                patch.object(trial, "_run", side_effect=AssertionError):
            plan = trial.preview(self.spec)
            self.assertFalse(plan["ocr_executed"])
            self.assertNotIn(self.spec[0], json.dumps(plan))
            self.assertNotEqual(plan["approval_sha256"], trial.preview(other)["approval_sha256"])
            with self.assertRaises(trial.BlockedError):
                trial.run(other, plan["approval_sha256"])
            replacement = self.root / "replacement"
            replacement.write_bytes(self.a.read_bytes())
            replacement.chmod(0o600)
            replacement.replace(self.a)
            with self.assertRaises(trial.BlockedError):
                trial.run(self.spec, plan["approval_sha256"])

    def test_wrong_or_duplicate_pin_wide_permissions_extra_member(self):
        name, first, second = self.spec
        for spec in ((name, second, first), (name, first, first), (name, first, "X" * 64)):
            with self.assertRaises(trial.BlockedError):
                trial.preview(spec)
        self.b.chmod(0o644)
        with self.assertRaises(trial.BlockedError):
            trial.preview(self.spec)
        self.b.chmod(0o600)
        (self.folder / "extra").write_bytes(b"unexpected")
        with self.assertRaises(trial.BlockedError):
            trial.preview(self.spec)

    def test_symlink_hardlink_and_source_cannot_be_output(self):
        with patch.dict(os.environ, {"TMPDIR": str(self.folder)}), self.assertRaises(trial.BlockedError):
            trial.preview(self.spec)
        source = self.root / "source"
        self.a.rename(source)
        self.a.symlink_to(source)
        with self.assertRaises(trial.BlockedError):
            trial.preview(self.spec)
        self.a.unlink()
        self.a.hardlink_to(source)
        with self.assertRaises(trial.BlockedError):
            trial.preview(self.spec)

    def test_exact_plane_only_even_if_pinned(self):
        good = self.a.read_bytes()
        for bad in (good[:-1], good + b"\n", good.replace(b"P5", b"P6"),
                    good.replace(b"212 100", b"211 100"), good.replace(b"255", b"100")):
            self.a.write_bytes(bad)
            with self.assertRaises(trial.BlockedError):
                trial.preview((self.spec[0], trial.sha(bad), self.spec[2]))

    def test_stale_after_preview(self):
        plan, pair, verify = trial._selection(self.spec)
        self.b.write_bytes(self.a.read_bytes())
        self.assertEqual(trial.sha(pair[1]), plan["plan"]["samples"][1]["pgm_sha256"])
        with self.assertRaises(trial.BlockedError):
            verify()


@unittest.skipUnless(sys.platform == "linux" and os.environ.get("OMNICRAWLER_LOCAL_ENG_LEASE") == "1",
                     "requires explicit local Linux OCR test approval")
class Native(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.enterContext(patch.dict(os.environ, {"TMPDIR": str(self.tmp)}))

    def _assert_clean(self):
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_real_command(self):
        preview = _cli("--samples", _RAW)
        result = _cli("--samples", _RAW, "--approve-local-ocr", "--approval-sha256", preview["approval_sha256"])
        self.assertEqual(result["status"], "verified")
        self.assertTrue(result["revoked_a"] and result["active_b_blocked_exclusive_lock"])
        self.assertTrue(result["missing_alias_failed"])
        self.assertEqual([r["text"] for r in result["observations"]], ["2048", "3264", "3264"])
        self.assertEqual(result["published_bytes"], 4113088)
        self.assertNotIn(str(self.tmp), json.dumps(result))
        self._assert_clean()

    def test_single_source_read_distinct_consumers_same_sealed_model(self):
        launched, read, popen = [], trial.read, subprocess.Popen

        def start(command, **options):
            self.assertEqual(command[0], "/usr/bin/tesseract")
            directory = Path(command[command.index("--tessdata-dir") + 1])
            self.assertTrue(directory.is_relative_to(self.tmp))
            self.assertNotIn("TESSDATA_PREFIX", options["env"])
            self.assertFalse(options["shell"])
            model, = directory.iterdir()
            self.assertEqual(model.stat().st_mode & 0o777, 0o400)
            self.assertEqual(directory.stat().st_mode & 0o777, 0o500)
            child = popen(command, **options)
            launched.append((child.pid, model.stat().st_ino, command[command.index("-l") + 1], model.stem))
            return child

        raw = '["4261","2048"]'
        with patch.object(subprocess, "Popen", side_effect=start), patch.object(trial, "read", wraps=read) as actual:
            result = trial.run(raw, trial.preview(raw)["approval_sha256"])
        self.assertEqual(sum(call.args[0] == trial._MODEL for call in actual.call_args_list), 1)
        self.assertEqual([x["text"] for x in result["observations"]], ["4261", "2048", "2048"])
        self.assertEqual(len(launched), 4)
        self.assertEqual(len({v[0] for v in launched}), 4)
        self.assertEqual(len({v[1] for v in launched}), 1)
        self.assertEqual([v[2] == v[3] for v in launched], [False, True, True, True])
        self._assert_clean()

    def test_unverified_asset_and_space_fail_before_ocr(self):
        raw = trial.preview(_RAW)["approval_sha256"]
        with patch.object(trial, "_run", side_effect=AssertionError):
            with patch.dict(trial._PINS, {str(trial._MODEL): "f" * 64}):
                with self.assertRaisesRegex(trial.BlockedError, "approval_mismatch"):
                    trial.run(_RAW, raw)
                with self.assertRaises(trial.BlockedError):
                    trial.run(_RAW, trial.preview(_RAW)["approval_sha256"])
            with patch.object(os, "statvfs") as fs:
                fs.return_value.f_bavail = 0
                fs.return_value.f_frsize = 4096
                with self.assertRaisesRegex(trial.BlockedError, "insufficient_space"):
                    trial.run(_RAW, raw)
        self._assert_clean()

    def test_changed_copy_and_unknown_entries_are_not_adopted(self):
        for mode in ("modified", "same_bytes_new_file", "extra"):
            with self.subTest(mode=mode), self.assertRaises(trial.BlockedError), trial._snapshot() as (path, check):
                if mode == "modified":
                    path.chmod(0o600)
                    path.write_bytes(b"corrupt")
                    path.chmod(0o400)
                else:
                    path.parent.chmod(0o700)
                    extra = path.with_name("other")
                    if mode == "extra":
                        extra.write_bytes(b"extra")
                    else:
                        extra.write_bytes(path.read_bytes())
                        extra.chmod(0o400)
                        extra.replace(path)
                    path.parent.chmod(0o500)
                check()
            self._assert_clean()

    def test_cancellation_and_missing_control_leave_no_trial(self):
        for cause in (KeyboardInterrupt(), trial.BlockedError("too_slow")):
            with patch.object(trial, "_run", side_effect=cause), self.assertRaises(type(cause)):
                trial.run(_RAW, trial.preview(_RAW)["approval_sha256"])
            self._assert_clean()

    def test_real_approved_pair_private_and_read_only(self):
        folder = self.tmp / "verified"
        path, left, right = _pair(folder)
        before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()}
        cli = ["--inputs", path, "--a-sha256", left, "--b-sha256", right]
        plan = _cli(*cli)
        self.assertFalse(plan["ocr_executed"])
        report = _cli(*cli, "--approve-local-ocr", "--approval-sha256", plan["approval_sha256"])
        self.assertEqual(report["status"], "verified")
        self.assertEqual([row["output_sha256"] for row in report["observations"]],
                         [trial.sha(v) for v in (b"2048\n", b"4261\n", b"4261\n")])
        self.assertNotIn(path, json.dumps(report))
        self.assertNotIn('"text"', json.dumps(report))
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir()})
        self.assertEqual(list(self.tmp.iterdir()), [folder])

    def test_input_drift_during_call_refuses_even_after_output_match(self):
        folder = self.tmp / "mutated"
        spec = _pair(folder)
        original = trial._invoke

        def change(*args, **kwargs):
            outcome = original(*args, **kwargs)
            if args[1]["project"] == "A":
                (folder / "B.pgm").write_bytes((folder / "A.pgm").read_bytes())
            return outcome

        with patch.object(trial, "_invoke", side_effect=change), self.assertRaises(trial.BlockedError):
            trial.run(spec, trial.preview(spec)["approval_sha256"])
        self.assertEqual(list(self.tmp.iterdir()), [folder])


if __name__ == "__main__":
    unittest.main()
