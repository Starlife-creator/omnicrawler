from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from omnicrawler.services.component_recipe import RecipeError, _place_raw_artifact, extract_artifact


class TestRawCopySnapshot(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source.bin"
        self.target = self.root / "target.bin"
        self.temp_name = self.root / f".{self.target.name}.{os.getpid()}.tmp"
        self.payload = b"ordinary raw fixture" * 60_000
        self.source.write_bytes(self.payload)
        self.target.write_bytes(b"previous normal output")

    def test_copy_refuses_unmatched_bytes_before_replacing_prior_destination(self) -> None:
        different_digest = hashlib.sha256(b"different ordinary fixture").hexdigest()
        with self.assertRaisesRegex(RecipeError, "落盘前哈希不符"):
            _place_raw_artifact(self.source, self.target, expected_sha256=different_digest)
        self.assertEqual(self.target.read_bytes(), b"previous normal output")
        self.assertFalse(self.temp_name.exists())

    def test_extractor_accepts_matching_bytes_and_no_digest_legacy_calls(self) -> None:
        for expected in (hashlib.sha256(self.payload).hexdigest(), None):
            with self.subTest(expected=expected):
                self.target.write_bytes(b"prior normal output")
                extract_artifact(self.source, self.target, artifact_format="raw", expected_sha256=expected)
                self.assertEqual(self.target.read_bytes(), self.payload)
                self.assertFalse(self.temp_name.exists())

    def test_occupied_temporary_file_is_not_removed(self) -> None:
        self.temp_name.write_bytes(b"unowned ordinary temporary bytes")
        with self.assertRaises(FileExistsError):
            _place_raw_artifact(self.source, self.target)
        self.assertEqual(self.target.read_bytes(), b"previous normal output")
        self.assertEqual(self.temp_name.read_bytes(), b"unowned ordinary temporary bytes")
