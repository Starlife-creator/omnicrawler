"""PDF producer to local records, a configured sink boundary and a comparable run.

The always-on case supplies only a workbench DB fixture. OMNI_TEST_MARKET_ROOT also
runs the same contract on the published workbench, using the host's shipped trust key.
The one-page failure is injected at the producer output, not a real OCR timeout.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from omnicrawler.core import runtime_paths
from omnicrawler.review.run_compare import compare_runs
from omnicrawler.services import document_facade
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.state import StateStore

from .test_native_pdf_main_records import _pdf, _setup


@pytest.fixture(params=["fixture-output", "signed-market"])
def workbench_plugins(request, tmp_path, monkeypatch):
    if request.param == "fixture-output":
        # Exercise all host stages normally; replace only the optional workbench.
        def settings(path):
            raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
            work = Path(raw["work_dir"])
            return SimpleNamespace(input_dir=Path(raw["input_dir"]), work_dir=work,
                                   output_dir=Path(raw["output_dir"]), database=work / "fixture.sqlite3")

        def produce(path, **_kwargs):
            project = settings(path)
            project.work_dir.mkdir(parents=True, exist_ok=True)
            receipts = (json.loads(line) for line in
                        (project.input_dir / "source_manifest.jsonl").read_bytes().splitlines())
            current, = (row for row in receipts if row["current_run"])
            digest = current["sha256"]
            with closing(sqlite3.connect(project.database)) as db, db:
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS documents(doc_id, sha256, status, page_count);
                    CREATE TABLE IF NOT EXISTS pages(doc_id, page_no, final_text, parse_method, ocr_status);
                    DELETE FROM pages;
                    DELETE FROM documents;
                """)
                db.execute("INSERT INTO documents VALUES(?, ?, 'extracted', 15)", (digest, digest))
                db.executemany("INSERT INTO pages VALUES(?, ?, ?, 'digital', 'skipped')",
                               [(digest, n, f"Fixture text on page {n}.") for n in range(1, 16)])
            return {"processing": {}, "extract": {}, "export": {}}

        monkeypatch.setattr(document_facade, "run_pdf_extraction", produce)
        monkeypatch.setattr(document_facade, "load_pdf_config", settings)
        yield {"paths": [], "enabled_market_plugins": []}
        return

    market = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not market:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT to also test the published signed workbench")
    from omnicrawler.plugins.market_client import download_and_verify
    from omnicrawler.services.plugin_application import PluginApplicationService

    trust_key = str(runtime_paths.application_dir() / "configs/plugin_trust.pub.pem")
    # Exercise the active project's relative plugin path, not any cwd/app fallback.
    dest = tmp_path / "extensions" / "pdf-tools"
    plugin = "document-workbench"
    download_and_verify(plugin, str(Path(market).resolve()), dest, trust_key)
    service = PluginApplicationService(dest, trust_key)
    approval = service.authorize_activation(service.preview_activation(plugin))
    monkeypatch.delenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", raising=False)
    monkeypatch.delenv("OMNICRAWL_PDF_PLUGIN_DIR", raising=False)
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    prefixes = ("omnicrawler_docs", "_pdf_workbench_")
    saved = {name: module for name, module in sys.modules.items() if name.startswith(prefixes)}
    old_path = sys.path[:]
    try:
        for name in saved:
            sys.modules.pop(name)
        settings = service.enable_project_plugin({"signature_policy": "strict", "trust_public_key": trust_key}, approval)
        settings["paths"] = [dest.relative_to(tmp_path).as_posix()]
        yield settings
    finally:
        sys.path[:] = old_path
        for name in list(sys.modules):
            if name.startswith(prefixes):
                sys.modules.pop(name)
        sys.modules.update(saved)


def test_pdf_pages_survive_shared_ingress_with_partial_revisit(tmp_path, workbench_plugins, monkeypatch):
    from omnicrawler.pipeline import core

    work, task, config = _setup(tmp_path, workbench_plugins, "none")
    config["project"]["task_id"] = "pdf-ingress"
    config["updates"] = {"enabled": True, "revisit_completed": True}
    config["incremental"] = {"skip_unchanged": False}
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    source = tmp_path / "sample.pdf"
    _pdf(source, [f"Invoice QA-2026-0008, distinct digital text on page {n}." for n in range(1, 16)])
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    seen = defaultdict(list)

    class CaptureSink:
        def write(self, run_id, request, records):
            for record in records:
                if record.record_type == "pdf_page":
                    seen[run_id].append((record.data["page_no"], request.fingerprint, record.data["pdf_record_key"]))
            return len(records)

        def close(self):
            pass

    build_sinks = core.build_record_sink_manager

    def add_local_capture(*args, **kwargs):
        sinks = build_sinks(*args, **kwargs)
        sinks.sinks.append(("local-capture", CaptureSink()))
        return sinks

    monkeypatch.setattr(core, "build_record_sink_manager", add_local_capture)
    side = ApplicationService(task).run()
    assert side["status"] == "succeeded" and side["records"] == 0 and not seen[side["run_id"]]
    config["processors"]["pdf"]["main_records"] = "pages"
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    app = ApplicationService(task)
    unmirrored = app.run()
    assert unmirrored["status"] == "succeeded" and unmirrored["pdf"]["main_records"]["records"] == 15
    assert not seen[unmirrored["run_id"]]  # Existing external destinations don't opt in to document contents.
    config["storage"] = {"records": {"include_pdf_projections": True}}
    task.write_text(yaml.safe_dump(config), encoding="utf-8")
    first = app.run()
    assert first["status"] == "succeeded" and first["pdf"]["main_records"]["records"] == 15

    # Same input, same task, same verified bytes. Only the producer's page-8
    # disposition changes, so the other 14 pages must keep their identities.
    produce = document_facade.run_pdf_extraction

    def one_page_failed(path, **kwargs):
        summary = produce(path, **kwargs)
        with closing(sqlite3.connect(document_facade.load_pdf_config(path).database)) as db, db:
            cursor = db.execute("UPDATE pages SET ocr_status='failed' WHERE doc_id=? AND page_no=8", (digest,))
            assert cursor.rowcount == 1
        return summary

    monkeypatch.setattr(document_facade, "run_pdf_extraction", one_page_failed)
    second = app.run()
    assert second["status"] == "partial_success"
    report = second["pdf"]["main_records"]
    assert (report["status"], report["records"], report["incomplete_sources"]) == ("partial", 14, 1)
    assert report["issues"] == {"empty_or_failed_page": 1}
    pages = set(range(1, 16))
    with StateStore(work / "state.sqlite3") as state:
        for run, expected in ((first, pages), (second, pages - {8})):
            run_id = run["run_id"]
            rows = state.rows("SELECT data_json, evidence_json, request_fingerprint FROM records "
                              "WHERE run_id=? AND record_type='pdf_page'", (run_id,))
            stored = set()
            for row in rows:
                data, evidence = json.loads(row["data_json"]), json.loads(row["evidence_json"])
                assert data["pdf_sha256"] == evidence["pdf_sha256"] == digest
                assert data["page_no"] == evidence["page_no"]
                assert row["request_fingerprint"] == evidence["request_fingerprint"]
                stored.add((data["page_no"], row["request_fingerprint"], data["pdf_record_key"]))
            assert len(rows) == len(stored) == len(seen[run_id]) == len(expected)
            assert {n for n, _, _ in stored} == expected
            assert set(seen[run_id]) == stored
        assert set(seen[second["run_id"]]) == {row for row in seen[first["run_id"]] if row[0] != 8}
        comparison = compare_runs(state, first["run_id"], second["run_id"])
    assert comparison["removed"] == comparison["modified"] == 0
    gap, = comparison["changes"]
    assert gap["change_type"] == "possibly_removed" and not gap["confirmed"] and gap["before"]["page_no"] == 8

    output = work / "output/records.jsonl"
    delivered = [json.loads(line) for line in output.read_bytes().splitlines()]
    assert len(delivered) == 14 and {row["data"]["page_no"] for row in delivered} == pages - {8}
    assert all(row["data"]["text"].strip() and row["data"]["pdf_sha256"] == digest for row in delivered)
    before = output.read_bytes()
    app.export(second["run_id"])
    assert output.read_bytes() == before and len(seen[second["run_id"]]) == 14

@pytest.mark.parametrize("workbench_plugins", ["signed-market"], indirect=True)
def test_published_workbench_reports_a_real_blank_page_with_ocr_disabled(tmp_path, workbench_plugins, monkeypatch):
    elsewhere = tmp_path / "other-launch-directory"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    work, task, _ = _setup(tmp_path, workbench_plugins, "pages")
    _pdf(tmp_path / "sample.pdf", ["" if n == 8 else f"Invoice QA-2026-0008. Digital text on page {n}."
                                   for n in range(1, 16)])
    result = ApplicationService(task).run()
    assert result["status"] == "partial_success"
    assert result["pdf"]["main_records"]["issues"] == {"empty_or_failed_page": 1}
    delivered = [json.loads(line) for line in (work / "output/records.jsonl").read_bytes().splitlines()]
    assert len(delivered) == result["pdf"]["main_records"]["records"] == 14
    assert {row["data"]["page_no"] for row in delivered} == set(range(1, 16)) - {8}
