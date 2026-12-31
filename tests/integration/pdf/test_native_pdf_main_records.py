"""Real native document-workbench -> main host SQLite/JSONL/CSV (ephemeral trust only)."""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from omnicrawler.core import runtime_paths
from omnicrawler.plugins import document_ocr_bridge, trust
from omnicrawler.plugins.identity import UserIdentity
from omnicrawler.plugins.package_importer import import_package_folder
from omnicrawler.plugins.package_manifest import (
    MAINTAINER_SIGNATURE_NAME,
    MANIFEST_NAME,
    sign_creator_package,
)
from omnicrawler.services.application_service import ApplicationService


@pytest.fixture
def signed_workbench(tmp_path, monkeypatch):
    market = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not market:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to the matching source candidate checkout")
    version = os.environ.get("OMNI_TEST_PDF_CANDIDATE", "1.0.2")
    source = Path(market) / "candidates" / "plugins" / "document-workbench" / version
    app = tmp_path / "test-app"
    (app / "configs").mkdir(parents=True)
    pack = tmp_path / "checked-source"
    shutil.copytree(source, pack, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    creator = UserIdentity("fixture", Ed25519PrivateKey.generate(), datetime.now(UTC))
    signer = Ed25519PrivateKey.generate()
    key = app / "configs/plugin_trust.pub.pem"
    key.write_bytes(signer.public_key().public_bytes(serialization.Encoding.PEM,
                                                      serialization.PublicFormat.SubjectPublicKeyInfo))
    sign_creator_package(pack, package_type="plugin", package_id="document-workbench", version=version,
                        identity=creator, legacy_target="plugin.py")
    (pack / MAINTAINER_SIGNATURE_NAME).write_bytes(signer.sign((pack / MANIFEST_NAME).read_bytes()))
    (pack / "plugin.py.sig").write_bytes(signer.sign((pack / "plugin.py").read_bytes()))
    import_package_folder(pack, tmp_path / "plugins_installed", source="market", approved_permissions={"component:ocr"},
                          maintainer_public_key=signer.public_key().public_bytes_raw())
    monkeypatch.setattr(runtime_paths, "application_dir", lambda: app)
    monkeypatch.setattr(document_ocr_bridge, "application_dir", lambda: app)
    monkeypatch.setattr(trust, "DEFAULT_TRUST_LIST", tmp_path / "test-trust.json")
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    monkeypatch.delenv("OMNICRAWL_PDF_PLUGIN_DIR", raising=False)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    before = {k:v for k,v in sys.modules.items() if k.startswith(("omnicrawler_docs", "_pdf_workbench_"))}
    syspath = sys.path[:]
    try:
        for name in before:
            sys.modules.pop(name)
        yield {"paths":["plugins_installed"], "trust_public_key":str(key), "signature_policy":"strict",
               "enabled_market_plugins":["document-workbench"], "permission_grants":{"document-workbench":{
                   "version":version,"artifact_sha256":hashlib.sha256((pack / MANIFEST_NAME).read_bytes()).hexdigest(),
                   "creator_fingerprint":creator.key_fingerprint,"permissions":["component:ocr"]}}}
    finally:
        for name in list(sys.modules):
            if name.startswith(("omnicrawler_docs", "_pdf_workbench_")):
                sys.modules.pop(name)
        sys.modules.update(before)
        sys.path[:] = syspath


def _pdf(path, words):
    from reportlab.pdfgen.canvas import Canvas
    gen = Canvas(str(path), invariant=1)
    for text in words:
        gen.drawString(30, 680, text)
        gen.showPage()
    gen.save()


def _setup(tmp, plugins, mode, *, workspace_name="work"):
    work = tmp / workspace_name
    pdf_config = tmp / "document.yaml"
    pdf_config.write_text(yaml.safe_dump({"project_name":"sample","input_dir":str(work / "artifacts/pdf"),
        "work_dir":str(work / "pdf/db"), "output_dir":str(work / "output/pdf"),
        "ocr":{"backend":"none"},"fields":[{"name":"invoice","label":"Invoice","type":"text","required":True,
        "patterns":[r"(?P<value>QA-2026-[0-9]{4})"]}]}), encoding="utf-8")
    task = tmp / "task.yaml"
    config = {"project":{"name":"records","root":str(tmp),"workspace":str(work)},
        "source":{"kind":"file","local_files":["sample.pdf"]}, "egress":{"enabled":False}, "plugins":plugins,
        "processors":{"pdf":{"enabled":True,"project_config":str(pdf_config),"skip_ocr":True,"main_records":mode}},
        "download":{"enabled":True,"extensions":[".pdf"],"verified_pdf_manifest":True},
        "outputs":{"jsonl":True,"csv":True,"xlsx":False,"privacy":{"enabled":True,"action":"label"}}}
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    return work, task, config


def test_real_pdf_records_and_default_sidecars(tmp_path, signed_workbench):
    work, task, config = _setup(tmp_path, signed_workbench, "none")
    source = tmp_path / "sample.pdf"
    _pdf(source, ["Invoice QA-2026-0008, fixture.reader@example.invalid with sufficient digital text.",
                  "Appendix for this invoice, second page has distinct digital text."])
    first = ApplicationService(task).run()
    assert first["status"] == "succeeded" and "main_records" not in first["pdf"]
    assert (work / "output/pdf/results.csv").is_file()
    direct = sqlite3.connect(work / "state.sqlite3")
    with direct:
        assert direct.execute("SELECT COUNT(*) FROM records WHERE record_type LIKE 'pdf_%'").fetchone()[0] == 0
    old_source = tmp_path / "fresh.pdf"
    _pdf(old_source, ["Invoice QA-2026-0019, fresh.reader@example.invalid with enough digital text.",
                      "Appendix from the NEW PDF, second page is independent."])
    config["source"]["local_files"] = ["fresh.pdf"]
    config["processors"]["pdf"]["main_records"] = "pages_and_documents"
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    second = ApplicationService(task).run()
    assert second["status"] == "succeeded", second
    report = second["pdf"]["main_records"]
    assert (report["sources"], report["records"], report["status"]) == (1,3,"complete"), report
    with direct:
        entries = direct.execute("SELECT record_type,source_url,data_json,evidence_json FROM records WHERE run_id=?",
                                 (second["run_id"],)).fetchall()
    direct.close()
    projected = [(kind, json.loads(data), json.loads(ev)) for kind,_,data,ev in entries if kind.startswith("pdf_")]
    assert len(projected) == 3
    digest = hashlib.sha256(old_source.read_bytes()).hexdigest()
    assert all(ev["pdf_sha256"] == digest for _,_,ev in projected)
    assert all(u == "urn:omnicrawler:pdf:"+digest for k,u,_,_ in entries if k.startswith("pdf_"))
    documents = [r for k,r,_ in projected if k == "pdf_document"]
    assert documents[0]["fields"] == {"invoice":"QA-2026-0019"} and documents[0]["field_pages"] == {"invoice":1}
    assert documents[0]["field_values"]["invoice"]["raw"] == "QA-2026-0019"
    assert documents[0]["field_values"]["invoice"]["normalized"] == "QA-2026-0019"
    region = documents[0]["field_regions"]["invoice"]
    assert region["status"] == "matched" and region["page_no"] == 1
    assert region["coordinate_system"] == "pdfplumber_points_top_left" and len(region["boxes"]) == 1
    box = region["boxes"][0]
    assert len(box) == 4 and box[0] < box[2] and box[1] < box[3]
    assert {r["page_no"] for k,r,_ in projected if k == "pdf_page"} == {1,2}
    assert any("fresh.reader@example.invalid" in str(row) for row in projected)  # original state
    output = work / "output"
    json_text = (output / "records.jsonl").read_text(encoding="utf-8")
    assert "fresh.reader@example.invalid" not in json_text and "QA-2026-0008" not in json_text
    exported = [json.loads(line) for line in json_text.splitlines()]
    assert {r["data"]["pdf_sha256"] for r in exported if r["record_type"].startswith("pdf_")} == {digest}
    with (output / "records.csv").open(encoding="utf-8-sig",newline="") as f:
        csv_rows = list(csv.DictReader(f))
    assert "QA-2026-0019" in str(csv_rows) and "fresh.reader@example.invalid" not in str(csv_rows)
    workbench = second["pdf"]["result"]
    if os.environ.get("OMNI_TEST_PDF_CANDIDATE") == "1.1.0":
        assert workbench["input_selection"] == "current_verified_batch"
        assert second["pdf"]["documents"] == 1
        assert workbench["processing"]["ingest"]["found"] == 1
        rows = [json.loads(line) for line in (output / "pdf/pages.jsonl").read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 2 and {row["doc_id"] for row in rows} == {digest}
        assert "QA-2026-0008" not in (output / "pdf/results.csv").read_text(encoding="utf-8-sig")
    else:
        assert workbench["input_selection"] == "legacy_directory_scan"
        assert second["pdf"]["documents"] == 2
    assert second["pdf_delivery"]["documents"] == 2
    assert second["pdf_delivery"]["run_evidence"]["distinct_contents"] == 1
    sidecars = {p:p.read_bytes() for p in (output / "pdf/results.csv", output / "pdf/pages.jsonl")}
    from omnicrawler.cli._main import main

    main(["export", "-c", str(task)])
    assert all(p.read_bytes() == content for p,content in sidecars.items())


def test_documents_without_values_do_not_replace_previous_good_exports(tmp_path, signed_workbench, capsys):
    from omnicrawler.cli._main import main

    work, task, config = _setup(tmp_path, signed_workbench, "documents")
    _pdf(tmp_path/"sample.pdf", ["Invoice QA-2026-0008, text fixture for a first confirmed delivery."])
    good = ApplicationService(task).run()
    assert good["pdf"]["main_records"]["records"] == 1

    _pdf(tmp_path/"irrelevant.pdf", ["Generic appendix text only; it contains no business field of interest."])
    config["source"]["local_files"] = ["irrelevant.pdf"]
    task.write_text(yaml.safe_dump(config),encoding="utf-8")
    output = work / "output"
    files = [output/"records.jsonl",output/"records.csv"]
    previous = [file.read_bytes() for file in files]
    capsys.readouterr()
    with pytest.raises(SystemExit) as failure:
        main(["run", "-c", str(task), "--json"])
    assert failure.value.code != 0
    envelope = json.loads(capsys.readouterr().out)
    assert not envelope["ok"]
    message = envelope["error"]["message"]
    assert [file.read_bytes() for file in files] == previous
    with sqlite3.connect(work/"state.sqlite3") as conn:
        (summary_json,) = conn.execute("SELECT summary_json FROM runs WHERE status='failed'").fetchone()
    assert "processors.pdf.main_records" in message
    assert "pages" in message and "字段" in message and "空白任务工作区" in message
    assert "Generic appendix" not in message
    report = json.loads(summary_json)["pdf"]["main_records"]
    assert report["mode"] == "documents" and report["status"] == "failed" and report["records"] == 0
    assert report["issues"] in ({"no_extracted_fields": 1}, {"record_without_fields": 1})

    # Reprocess the exact same file in a clean workspace, never import an old run's receipt.
    fresh, task, config = _setup(tmp_path, signed_workbench, "pages", workspace_name="pages-work")
    config["source"]["local_files"] = ["irrelevant.pdf"]
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    recovered = ApplicationService(task).run()
    assert recovered["pdf"]["main_records"]["status"] == "complete"
    assert [file.read_bytes() for file in files] == previous
    page_rows = [json.loads(line) for line in (fresh/"output/records.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(page_rows) == 1 and page_rows[0]["record_type"] == "pdf_page"
    assert "Generic appendix" in page_rows[0]["data"]["text"]


def test_pdf_projection_preserves_raw_and_normalized_field_with_bbox(tmp_path, signed_workbench):
    work, task, _ = _setup(tmp_path, signed_workbench, "documents")
    _pdf(tmp_path / "sample.pdf", ["Invoice QA-2026-0008. Booking code 0017 on this page."])
    native = tmp_path / "document.yaml"
    settings = yaml.safe_load(native.read_text(encoding="utf-8"))
    settings["fields"].append({"name": "booking", "label": "Booking", "type": "number",
                               "required": True, "patterns": [r"Booking code (?P<value>0[0-9]{3})"]})
    native.write_text(yaml.safe_dump(settings), encoding="utf-8")
    result = ApplicationService(task).run()
    assert result["status"] == "succeeded"
    rows = [json.loads(line) for line in (work / "output/records.jsonl").read_text(encoding="utf-8").splitlines()]
    document = next(row["data"] for row in rows if row["record_type"] == "pdf_document")
    assert document["fields"]["booking"] == "17"
    assert document["field_values"]["booking"]["raw"] == "0017"
    assert document["field_values"]["booking"]["normalized"] == "17"
    region = document["field_regions"]["booking"]
    assert region["status"] == "matched" and region["page_no"] == 1 and region["boxes"]
    assert document["field_regions"]["invoice"]["status"] == "matched"


def test_valid_and_invalid_documents_report_partial_without_stale_imports(tmp_path, signed_workbench):
    work, task, config = _setup(tmp_path, signed_workbench, "pages_and_documents")
    _pdf(tmp_path/"sample.pdf", ["Invoice QA-2026-0008, validated digital content for a mixed delivery."])
    (tmp_path/"broken.pdf").write_bytes(b"%PDF-1.4\n% synthetic incomplete fixture\n")
    config["source"]["local_files"].append("broken.pdf")
    task.write_text(yaml.safe_dump(config),encoding="utf-8")
    result = ApplicationService(task).run()
    assert result["status"] == "partial_success"
    # File integrity is evidence of a download, not of usable content.
    evidence = result["pdf_delivery"]["run_evidence"]
    assert evidence["verified_receipts"] == evidence["distinct_contents"] == 2
    assert evidence["evidence"] == "file_integrity_only"
    assert result["pdf"]["main_records"] == {"mode":"pages_and_documents", "status":"partial",
        "sources":2, "records":2, "incomplete_sources":1, "issues":{"document_not_ready":1}}
    delivered = [json.loads(line) for line in (work/"output/records.jsonl").read_text().splitlines()]
    assert sum(row["record_type"] == "pdf_document" for row in delivered) == 1


@pytest.mark.parametrize(("mode", "issues", "missing_fields"), [
    ("documents", {"record_without_fields": 1}, True),
    ("pages_and_documents", {"no_extracted_fields": 1, "record_without_fields": 1}, True),
    ("documents", {"document_not_ready": 1}, False),
    ("documents", {"record_without_fields": 1, "missing_verified_source": 1}, False),
    ("documents", {"rejected_record": 1}, False),
    ("pages", {"no_page_text": 1}, False),
])
def test_pdf_diagnostics_only_describe_missing_fields_for_field_only_failures(mode, issues, missing_fields):
    from omnicrawler.pipeline_ops.pdf_records import projection_issue_message

    message = projection_issue_message({"mode": mode, "incomplete_sources": 1, "issues": issues})
    assert ("设为 pages" in message) is missing_fields
    assert ("检查点" in message) is not missing_fields


def test_record_group_must_match_per_field_lineage():
    from omnicrawler.pipeline_ops.pdf_records import _InvalidDocumentError, _read_doc

    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE documents(doc_id,sha256,status,page_count);
            CREATE TABLE records(record_id,doc_id,record_index,review_status,validation_status);
            CREATE TABLE field_values(record_id,field_name,raw_value,normalized_value,page_no);
            CREATE TABLE record_page_groups(record_id,group_index,first_page,last_page);
            INSERT INTO documents VALUES('hash','hash','extracted',4);
            INSERT INTO records VALUES('group2','hash',2,'needs_review','valid');
            INSERT INTO record_page_groups VALUES('group2',2,3,4);
            INSERT INTO field_values VALUES('group2','invoice','0007','0007',3);
        """)
        rows, issues = _read_doc(db, "hash", "documents", "urn:fixture", "fp", True)
        assert not issues and len(rows) == 1
        assert rows[0].data["field_pages"] == {"invoice": 3}
        assert rows[0].data["page_group"] == {"index":2, "first_page":3, "last_page":4}
        db.execute("UPDATE field_values SET page_no=1")
        with pytest.raises(_InvalidDocumentError, match="field_outside_group"):
            _read_doc(db, "hash", "documents", "urn:fixture", "fp", True)


def test_real_source_revision_preserves_old_confirmed_generation_and_review(tmp_path, signed_workbench):
    from omnicrawler.core.config import load_config
    from omnicrawler.services import document_facade

    work, task, config = _setup(tmp_path, signed_workbench, "pages_and_documents")
    config["processors"]["pdf"]["require_confirmed_generation"] = True
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    settings = yaml.safe_load((tmp_path / "document.yaml").read_text(encoding="utf-8"))
    settings["validation"] = {"auto_accept_confidence": 0.99}
    (tmp_path / "document.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
    source = tmp_path / "sample.pdf"
    _pdf(source, ["Invoice QA-2026-0008, first revision for the confirmed generation."])
    first = ApplicationService(task).run()
    assert first["status"] == "succeeded", first
    generation = first["pdf"]["result"]["confirmed_generation"]
    base = work / "pdf/db/confirmed-v1/generations" / generation
    before = {str(p.relative_to(base)): p.read_bytes() for p in base.rglob("*") if p.is_file()}
    exported = first["pdf"]["result"]["export"]["files"]
    with Path(exported["review_csv"]).open(encoding="utf-8-sig", newline="") as stream:
        (row,) = list(csv.DictReader(stream))
    row["复核决定"] = "accept"
    row["复核备注"] = "reviewed first revision"
    review_sheet = tmp_path / "review-a.csv"
    with review_sheet.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(row))
        writer.writeheader()
        writer.writerow(row)
    with document_facade.document_project(load_config(task)):
        module = document_facade.require_document()
        reviewed = module.run_operation("pdf.apply_review", {
            "config_path": str(tmp_path / "document.yaml"),
            "review_path": str(review_sheet),
            "expected_generation": generation,
            "confirm_generation": True,
        })
    assert reviewed.get("ok") is True, reviewed
    approved = work / "pdf/db/confirmed-v1/generations" / reviewed["confirmed_generation"]
    with sqlite3.connect(approved / "snapshot.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM review_receipts").fetchone() == (1,)
    reviewed_state = {str(p.relative_to(approved)): p.read_bytes() for p in approved.rglob("*") if p.is_file()}
    approved_id = reviewed["confirmed_generation"]
    _pdf(source, ["Invoice QA-2026-0019, revised original must not replace the old decision."])
    second = ApplicationService(task).run()
    assert second["status"] == "succeeded", second
    new_generation = second["pdf"]["result"]["confirmed_generation"]
    assert new_generation not in {generation, approved_id}
    assert all((base / name).read_bytes() == data for name, data in before.items())
    assert all((approved / name).read_bytes() == data for name, data in reviewed_state.items())
    new_base = work / "pdf/db/confirmed-v1/generations" / new_generation
    with sqlite3.connect(new_base / "snapshot.sqlite3") as db:
        assert db.execute("SELECT COUNT(*) FROM review_receipts").fetchone() == (0,)
    with Path(second["pdf"]["result"]["export"]["files"]["review_csv"]).open(encoding="utf-8-sig", newline="") as stream:
        assert len(list(csv.DictReader(stream))) == 1


def test_unrelated_project_is_refused_before_any_workbench_writes(tmp_path, signed_workbench):
    _, task, _ = _setup(tmp_path, signed_workbench, "pages")
    _pdf(tmp_path/"sample.pdf", ["Invoice QA-2026-0008, text fixture"])
    native = tmp_path/"document.yaml"
    settings = yaml.safe_load(native.read_text())
    wrong_input = tmp_path/"unrelated"
    wrong_input.mkdir()
    _pdf(wrong_input/"unrelated.pdf", ["Invoice QA-2026-9988, not part of this task"])
    settings["input_dir"] = str(wrong_input)
    other_out = tmp_path/"unrelated-output"
    settings["output_dir"] = str(other_out)
    native.write_text(yaml.safe_dump(settings), encoding="utf-8")
    with pytest.raises(ValueError, match="PDF 主记录"):
        ApplicationService(task).run()
    assert not other_out.exists() and not (wrong_input/"source_manifest.jsonl").exists()


def test_real_explicit_groups_reach_each_workbench_record(tmp_path, signed_workbench):
    from omnicrawler.core.config import load_config
    from omnicrawler.services import document_facade

    work, task, _ = _setup(tmp_path, signed_workbench, "pages_and_documents")
    # Old signed/candidate workbenches do not support grouping: don't claim support.
    with document_facade.document_project(load_config(task)):
        module = document_facade.require_document()
        directory = Path(module.__file__).parent
    if not (directory/"omnicrawler_docs/pdfx/record_groups.py").is_file():
        pytest.skip("Requires the document-workbench page-group candidate source")
    source = tmp_path/"sample.pdf"
    _pdf(source, ["Invoice QA-2026-0008, alpha reference on the first page.",
                  "Continuation text belongs to the same first invoice.",
                  "Invoice QA-2026-0019, second invoice should not be merged."])
    sha = hashlib.sha256(source.read_bytes()).hexdigest()
    native = tmp_path/"document.yaml"
    settings = yaml.safe_load(native.read_text())
    settings["extraction"] = {"record_grouping":{"mode":"page_groups","documents":{sha:[[1,2],[3,3]]}}}
    native.write_text(yaml.safe_dump(settings),encoding="utf-8")
    from omnicrawler.cli._main import main

    with pytest.raises(SystemExit) as exit_status:
        main(["run", "-c", str(task)])
    assert exit_status.value.code == 0
    with sqlite3.connect(work/"state.sqlite3") as state:
        result = json.loads(state.execute("SELECT summary_json FROM runs").fetchone()[0])
    assert result["status"] == "succeeded", result
    rows = [json.loads(line) for line in (work/"output/records.jsonl").read_text(encoding="utf-8").splitlines()]
    docs = [r["data"] for r in rows if r["record_type"] == "pdf_document"]
    assert sorted((r["fields"]["invoice"],r["field_pages"]["invoice"],
                   r["page_group"]["first_page"],r["page_group"]["last_page"]) for r in docs) == [
                       ("QA-2026-0008",1,1,2),("QA-2026-0019",3,3,3)]
    assert result["pdf"]["main_records"]["records"] == 5


def test_rotated_page_pdf_evidence_is_extracted_and_gui_readable(tmp_path, signed_workbench):
    from pypdf import PdfReader, PdfWriter

    work, task, config = _setup(tmp_path, signed_workbench, "pages_and_documents")
    source = tmp_path / "before-rotation.pdf"
    _pdf(source, ["Cover page without an invoice identifier.",
                  "Invoice QA-2026-0099 with enough digital text."])
    reader = PdfReader(str(source))
    writer = PdfWriter()
    for index, page in enumerate(reader.pages):
        if index == 1:
            page.rotate(90)
        writer.add_page(page)
    rotated = tmp_path / "rotated.pdf"
    with rotated.open("wb") as handle:
        writer.write(handle)
    assert int(PdfReader(str(rotated)).pages[1].rotation) == 90
    config["source"]["local_files"] = ["rotated.pdf"]
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    result = ApplicationService(task).run()
    assert result["status"] == "succeeded", result
    output = work / "output"
    exported = [json.loads(line) for line in
                (output / "records.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    documents = [row for row in exported if row["record_type"] == "pdf_document"]
    assert len(documents) == 1
    document = documents[0]
    assert document["data"]["fields"]["invoice"] == "QA-2026-0099"
    assert document["data"]["field_pages"]["invoice"] == 2
    assert document["data"]["field_regions"]["invoice"]["page_no"] == 2
    pages = [row for row in exported if row["record_type"] == "pdf_page"]
    second = next(row for row in pages if row["data"]["page_no"] == 2)
    assert "QA-2026-0099" in second["data"]["text"]
    qt = pytest.importorskip("PySide6.QtWidgets")
    from PySide6.QtCore import QModelIndex

    from omnicrawler.gui.views.result_table import ResultTable

    app = qt.QApplication.instance() or qt.QApplication([])
    table = ResultTable()
    try:
        csv_path = output / "records.csv"
        jsonl_path = output / "records.jsonl"
        assert table._model.load_file(csv_path)
        headers = list(table._model.headers)
        assert "record_id" in headers
        column = headers.index("record_id")
        row = next(r for r in range(table._model.rowCount())
                   if table._model.data(table._model.index(r, column)) == document["record_id"])
        table._filepath = csv_path
        table._delivery_evidence = (result["run_id"], jsonl_path)
        table._evidence_cache[document["record_id"]] = document
        table._show_evidence(table._proxy.index(row, 0), QModelIndex())
        text = table._evidence.toPlainText()
        assert table._current_evidence_record["record_id"] == document["record_id"]
        assert "pdf_sha256" in text and "field_pages" in text and "QA-2026-0099" in text
    finally:
        table.close()
        app.processEvents()
