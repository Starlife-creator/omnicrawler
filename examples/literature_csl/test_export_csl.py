import itertools
import json
import tempfile
import unittest
from pathlib import Path

from export_csl import convert, export_file, read_records

FIXTURE = Path(__file__).with_name("sample.records.jsonl")


class LiteratureExportTest(unittest.TestCase):
    def setUp(self):
        self.rows = list(read_records(FIXTURE))
        self.items, self.report = convert(self.rows)

    def test_doi_normalization_and_fill(self):
        paper = self.items[0]
        self.assertEqual(paper["DOI"], "10.9999/demo")
        self.assertEqual(paper["container-title"], "示例期刊")
        self.assertEqual(paper["type"], "article-journal")
        self.assertEqual(self.report["sources"][paper["id"]], ["r1", "r2"])

    def test_without_doi_same_title_is_not_evidence_of_identity(self):
        self.assertEqual([r["id"] for r in self.items[1:]], ["record:r3", "record:r4"])
        self.assertNotIn("DOI", self.items[1])
        self.assertEqual(self.items[1]["type"], "article")

    def test_unicode_and_no_guessing_at_name_boundaries(self):
        self.assertEqual(self.items[0]["author"], [{"family": "陈", "given": "晨"},
                                                  {"literal": "Équipe Nord"}])
        self.assertEqual(self.items[1]["author"], [{"literal": "李明, García M."}])

    def test_report_shows_both_claims_and_choice(self):
        by_field = {c["field"]: c for c in self.report["conflicts"]}
        self.assertEqual(set(by_field), {"issued", "title"})
        self.assertEqual(by_field["title"]["selected_record_id"], "r1")
        self.assertEqual(by_field["title"]["candidates"], [
            {"record_id": "r1", "value": "目录研究"}, {"record_id": "r2", "value": "目录研究：扩展版"}])
        self.assertEqual(self.items[0]["issued"], {"date-parts": [[2024]]})

    def test_input_permutations_produce_identical_serialization(self):
        baseline = json.dumps((self.items, self.report), ensure_ascii=False)
        for permutation in itertools.permutations(self.rows):
            self.assertEqual(json.dumps(convert(permutation), ensure_ascii=False), baseline)

    def test_invalid_records_fail_before_export(self):
        for bad in ({"doi": "not a DOI"}, {"year": True}, {"authors": [123]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                convert([{"record_id": "x", "data": {"title": "paper", **bad}}])
        with self.assertRaisesRegex(ValueError, "duplicate input record_id"):
            convert([self.rows[0], self.rows[0]])
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "bad").write_text('{"record_id":', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "line 1"):
                export_file(folder / "bad", folder / "out")
            self.assertFalse((folder / "out").exists())

    def test_files_are_utf8_and_existing_directory_is_never_overwritten(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "out"
            export_file(FIXTURE, out)
            references = (out / "references.csl.json").read_bytes()
            self.assertIn("目录研究".encode(), references)
            self.assertEqual(json.loads(references), self.items)
            self.assertEqual(json.loads((out / "conflicts.json").read_bytes()), self.report)
            with self.assertRaises(FileExistsError):
                export_file(FIXTURE, out)
