from __future__ import annotations

import hashlib
import json

import pytest
import yaml

from omnicrawler.core.config import load_config
from omnicrawler.services import document_facade
from omnicrawler.services.application_service import ApplicationService

from .test_native_pdf_main_records import _pdf, _setup, signed_workbench  # noqa: F401


@pytest.mark.parametrize(("mode", "status", "page_count", "document_count", "report_status", "issues"), [
    ("none", "succeeded", 0, 0, None, None),
    ("pages", "partial_success", 14, 0, "partial", {"empty_or_failed_page": 1}),
    ("documents", "succeeded", 0, 1, "complete", {}),
    ("pages_and_documents", "partial_success", 14, 1, "partial", {"empty_or_failed_page": 1}),
])
def test_15_page_blank_middle_page_all_modes(
    tmp_path, signed_workbench, mode, status, page_count, document_count, report_status, issues  # noqa: F811
):  # noqa: ANN001
    work, task, _ = _setup(tmp_path, signed_workbench, mode)
    source = tmp_path / "sample.pdf"
    _pdf(source, ["" if n == 8 else f"Invoice QA-2026-0008, digital text on page {n}." for n in range(1, 16)])
    original = source.read_bytes()
    result = ApplicationService(task).run()
    assert result["status"] == status
    assert source.read_bytes() == original
    records = [json.loads(line) for line in (work / "output/records.jsonl").read_text(encoding="utf-8").splitlines()]
    pages = [row for row in records if row["record_type"] == "pdf_page"]
    documents = [row for row in records if row["record_type"] == "pdf_document"]
    assert len(pages) == page_count and len(documents) == document_count
    expected_pages = [n for n in range(1, 16) if n != 8] if page_count else []
    assert sorted(row["data"]["page_no"] for row in pages) == expected_pages
    digest = hashlib.sha256(original).hexdigest()
    assert all(row["data"]["pdf_sha256"] == digest for row in pages + documents)
    report = result.get("pdf", {}).get("main_records")
    if mode == "none":
        assert report is None
    else:
        assert report["status"] == report_status and report["issues"] == issues
        assert report["records"] == page_count + document_count
    if documents:
        assert any(row["data"]["fields"].get("invoice") == "QA-2026-0008" for row in documents)
        assert any(row["data"]["field_pages"].get("invoice") == 1 for row in documents)


@pytest.mark.parametrize("mode", ["pages", "pages_and_documents"])
def test_blank_page_keeps_other_pages_through_updates_and_replay(  # noqa: F811
    tmp_path, signed_workbench, mode  # noqa: F811
):  # noqa: ANN001
    work, task, config = _setup(tmp_path, signed_workbench, mode)
    _pdf(tmp_path / "sample.pdf", ["" if n == 8 else f"Invoice QA-2026-0008, digital page {n}." for n in range(1, 16)])
    config["updates"] = {"enabled": True, "revisit_completed": True}
    task.write_text(__import__("yaml").safe_dump(config), encoding="utf-8")
    first = ApplicationService(task).run()
    second = ApplicationService(task).run()
    assert first["status"] == second["status"] == "partial_success"
    rows = [json.loads(line) for line in (work / "output/records.jsonl").read_text(encoding="utf-8").splitlines()]
    page_rows = [row for row in rows if row["record_type"] == "pdf_page"]
    assert len(page_rows) == 14 and 8 not in {row["data"]["page_no"] for row in page_rows}

@pytest.mark.parametrize("mode", ["documents", "pages_and_documents"])
def test_three_page_group_preserves_cross_page_record_lineage(tmp_path, signed_workbench, mode):  # noqa: F811, ANN001
    work, task, config = _setup(tmp_path, signed_workbench, mode)
    source = tmp_path / "sample.pdf"
    _pdf(source, [
        "Invoice QA-2026-0008, alpha reference on the first page.",
        "Continuation text belongs to the same first invoice.",
        "Continuation text on the third page of the same invoice.",
        "Invoice QA-2026-0019, second invoice should not be merged.",
    ])
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    with document_facade.document_project(load_config(task)):
        module = document_facade.require_document()
        directory = __import__("pathlib").Path(module.__file__).parent
    if not (directory / "omnicrawler_docs/pdfx/record_groups.py").is_file():
        pytest.skip("Requires the document-workbench page-group candidate source")
    project = tmp_path / "document.yaml"
    settings = yaml.safe_load(project.read_text(encoding="utf-8"))
    settings["extraction"] = {"record_grouping": {"mode": "page_groups", "documents": {digest: [[1, 3], [4, 4]]}}}
    project.write_text(yaml.safe_dump(settings), encoding="utf-8")
    result = ApplicationService(task).run()
    assert result["status"] == "succeeded"
    rows = [json.loads(line) for line in (work / "output/records.jsonl").read_text(encoding="utf-8").splitlines()]
    docs = [row["data"] for row in rows if row["record_type"] == "pdf_document"]
    assert sorted((row["fields"]["invoice"], row["field_pages"]["invoice"],
                   row["page_group"]["first_page"], row["page_group"]["last_page"]) for row in docs) == [
                       ("QA-2026-0008", 1, 1, 3), ("QA-2026-0019", 4, 4, 4),
                   ]
    pages = [row["data"]["page_no"] for row in rows if row["record_type"] == "pdf_page"]
    assert pages == ([1, 2, 3, 4] if mode == "pages_and_documents" else [])
