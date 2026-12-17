"""Owned fixture for the real host pipeline + native projection reader.

Only the optional producer and its pre-existing admission are fixture-provided.
There is no registration, activation, network, signing or runtime policy change.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import socket
import sqlite3
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import yaml

from omnicrawler.services import document_facade
from omnicrawler.services.application_service import ApplicationService

from .test_native_pdf_main_records import _pdf, _setup


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_json(path, payload):
    path.write_text(json.dumps(payload), encoding="utf-8")


def _db(path, digest, label, project_id, *, no_receipts=False, pending=False, incomplete=False):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            CREATE TABLE project_identity(singleton, project_id);
            CREATE TABLE documents(doc_id, sha256, status, page_count);
            CREATE TABLE pages(doc_id, page_no, final_text, parse_method, ocr_status,
                               needs_ocr, native_text, printable_chars);
        """)
        if not no_receipts:
            db.execute("CREATE TABLE review_receipts(receipt_id)")
        db.execute("INSERT INTO project_identity VALUES(1, ?)", (project_id,))
        db.execute("INSERT INTO documents VALUES(?,?, 'extracted',?)", (digest, digest, 2 if incomplete else 1))
        db.execute("INSERT INTO pages VALUES(?,1,?,'native',?,?,?,?)",
                   (digest, label, "pending" if pending else "not_needed", int(pending), label, len(label)))


def _output(output, project_id, digest, outcome):
    leaf = output / "text" / "page.txt"
    leaf.parent.mkdir(parents=True)
    leaf.write_text("owned nested leaf", encoding="utf-8")
    names = {
        "excel": "extraction_results.xlsx",
        "results_csv": "results.csv",
        "review_csv": "review_queue.csv",
        "long_csv": "field_values_long.csv",
        "documents_csv": "documents.csv",
        "errors_csv": "errors.csv",
        "pages_jsonl": "pages.jsonl",
        "text_manifest": "text_manifest.csv",
        "sources_csv": "sources.csv",
        "summary": "summary.json",
    }
    if outcome == "missing_excel":
        names.pop("excel")
    manifest = io.StringIO(newline="")
    writer = csv.writer(manifest)
    writer.writerow(["文档ID", "TXT路径", "TXT_SHA256", "TXT字节数"])
    if outcome != "missing_text":
        writer.writerow([digest, leaf, _sha(leaf), leaf.stat().st_size])
    else:
        leaf.unlink()
    for role, name in names.items():
        if role != "summary":
            (output / name).write_text(manifest.getvalue() if role == "text_manifest" else "owned fixture\n",
                                       encoding="utf-8")
    summary = {"project_id": project_id, "files": {role: str(output / name) for role, name in names.items()},
               "sha256": {role: _sha(output / name) for role, name in names.items() if role != "summary"}}
    _write_json(output / "summary.json", summary)
    return leaf


class Producer:
    DOCUMENT_OPERATIONS_VERSION = 3
    DOCUMENT_CONFIRMED_CONFIG_VERSION = 1

    def __init__(self, tmp):
        self.outcome = "success"
        self.generation = None
        self.project_id = uuid4().hex
        self.calls = []
        self.config_modes = []
        self.__file__ = str(tmp / "non-installed-fixture" / "plugin.py")

    def run_operation(self, operation, payload):
        path = Path(payload["config_path"] if operation == "pdf.load_config" else payload["args"][0])
        opts = yaml.safe_load(path.read_text(encoding="utf-8"))
        work = Path(opts["work_dir"])
        project = SimpleNamespace(input_dir=Path(opts["input_dir"]), work_dir=work,
                                  output_dir=Path(opts["output_dir"]), database=work / "legacy.sqlite3")
        if operation == "pdf.load_config":
            self.config_modes.append(payload.get("confirmed", False))
            return project
        assert operation == "pdf.extract"
        kwargs = payload["kwargs"]
        self.calls.append(kwargs)
        source = kwargs.get("selected_sources")
        if source:
            (one,) = source
        else:
            incoming = project.input_dir / "source_manifest.jsonl"
            (one,) = [json.loads(line) for line in incoming.read_text().splitlines() if json.loads(line)["current_run"]]
        work.mkdir(parents=True, exist_ok=True)
        project.database.unlink(missing_ok=True)
        _db(project.database, one["sha256"], "LEGACY writable PDF database", self.project_id)
        ok_stage = {"processing": {}, "extract": {}, "export": {}}
        if not kwargs.get("confirm_generation"):
            return ok_stage
        if self.outcome == "failed":
            return {**ok_stage, "extract": {"failed": True}, "confirmed_generation": self.generation}
        if self.outcome == "cancelled":
            return {**ok_stage, "stopped": True, "cancelled": True, "confirmed_generation": self.generation}
        if self.outcome == "stale_reply":
            return {**ok_stage, "confirmed_generation": self.generation}
        if self.outcome == "no_reply":
            return ok_stage
        run = kwargs["host_run_id"]
        previous = self.generation
        self.generation = uuid4().hex
        base = work / "confirmed-v1"
        generation = base / "generations" / self.generation
        path_snapshot = "inputs/0/sample.pdf"
        source_file = generation / path_snapshot
        source_file.parent.mkdir(parents=True)
        source_file.write_bytes(Path(one["file_path"]).read_bytes())
        pending = self.outcome == "ocr_pending_short_header"
        _db(generation / "snapshot.sqlite3", one["sha256"], "QA" if pending else f"CONFIRMED {self.generation}",
            uuid4().hex if self.outcome == "other_project" else self.project_id,
            no_receipts=self.outcome == "missing_review_history", pending=pending,
            incomplete=self.outcome == "missing_physical_page")
        output = generation / "output"
        text = _output(output, self.project_id, one["sha256"], self.outcome)
        manifest = generation / "manifest.json"
        entries = {p.relative_to(generation).as_posix(): {"sha256": _sha(p), "size": p.stat().st_size}
                   for p in generation.rglob("*") if p.is_file()}
        _write_json(manifest, {
            "schema": 1, "generation": self.generation, "project_id": self.project_id,
            "host_run_id": "wrong-run" if self.outcome == "other_run" else run,
            "config_sha256": _sha(path), "project_config_path": str(path.resolve()), "previous_generation": previous,
            "database": "snapshot.sqlite3", "output": "output", "summary": "output/summary.json",
            "sources": [{**one, "source_url": "urn:wrong" if self.outcome == "other_source" else one["source_url"],
                         "snapshot": path_snapshot}],
            "files": entries,
        })
        _write_json(base / "current.json", {"schema": 1, "generation": self.generation, "project_id": self.project_id,
                    "manifest_sha256": _sha(manifest)})
        if self.outcome == "modified_output":
            text.write_text("modified local leaf", encoding="utf-8")
        if self.outcome == "modified_config":
            path.write_bytes(path.read_bytes() + b"\n# changed after confirmation")
        if self.outcome == "wrong_pointer":
            _write_json(base / "current.json", {"schema": 1, "generation": previous,
                                               "project_id": self.project_id, "manifest_sha256": _sha(manifest)})
        if self.outcome == "unpublished":
            (base / "current.json").unlink()
        return {**ok_stage, "confirmed_generation": self.generation}


@pytest.fixture
def lane(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        raise AssertionError("offline PDF fixture")

    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setenv("OMNICRAWL_INSTALL_ROOT", str(tmp_path / "app"))
    producer = Producer(tmp_path)
    monkeypatch.setattr(document_facade, "require_document", lambda op: producer)
    work, task, settings = _setup(tmp_path, {"paths": [], "enabled_market_plugins": []}, "pages")
    settings["incremental"] = {"skip_unchanged": False}
    for name in ("sample.pdf", "retry.pdf"):
        _pdf(tmp_path / name, ["Owned report QA-2026-1401 with recognisable digital text for the PDF fixture."])
    settings["processors"]["pdf"].update(require_confirmed_generation=True, skip_ocr=True)
    task.write_text(yaml.safe_dump(settings), encoding="utf-8")
    return work, task, settings, producer


def _pages(work, run=None):
    with closing(sqlite3.connect(work / "state.sqlite3")) as db:
        query = "SELECT data_json FROM records WHERE record_type='pdf_page'"
        args = (run,) if run else ()
        return [json.loads(data)["text"] for (data,) in db.execute(query + (" AND run_id=?" if run else ""), args)]


def test_exact_confirmation_used_instead_of_writable_database(lane):
    work, task, _, producer = lane
    result = ApplicationService(task).run()
    assert result["pdf"]["main_records"]["records"] == 1
    assert _pages(work, result["run_id"]) == ["CONFIRMED " + producer.generation]
    assert producer.calls[0]["confirm_generation"] is True
    assert producer.calls[0]["host_run_id"] == result["run_id"]


@pytest.mark.parametrize("outcome", [
    "failed", "cancelled", "stale_reply", "no_reply", "modified_output", "modified_config",
    "other_run", "other_source", "other_project", "wrong_pointer", "unpublished", "missing_excel", "missing_text",
    "missing_review_history", "ocr_pending_short_header", "missing_physical_page",
])
def test_no_fallback_and_no_projection_from_failed_or_inconsistent_next_attempt(outcome, lane):
    work, task, settings, producer = lane
    a = ApplicationService(task).run()
    assert _pages(work, a["run_id"]) == ["CONFIRMED " + producer.generation]
    producer.outcome = outcome
    if outcome == "ocr_pending_short_header":
        _pdf(task.parent / "retry.pdf", ["QA"])
    # Different request, still identical PDF bytes unless testing a new short header.
    settings["source"]["local_files"] = ["retry.pdf"]
    task.write_text(yaml.safe_dump(settings), encoding="utf-8")
    with closing(sqlite3.connect(work / "state.sqlite3")) as db:
        aid = a["run_id"]
        expectation = nullcontext() if outcome == "cancelled" else pytest.raises(ValueError, match="PDF 主记录")
        with expectation:
            ApplicationService(task).run()
        (bid, bstatus, data) = db.execute("SELECT run_id,status,summary_json FROM runs WHERE run_id<>?", (aid,)).fetchone()
    assert not _pages(work, bid)
    assert len(_pages(work)) == 1
    assert bstatus == ("cancelled" if outcome == "cancelled" else "failed")
    if outcome == "failed":
        assert json.loads(data)["pdf"]["main_records"]["issues"] == {"stage_incomplete": 1}
    elif outcome != "cancelled":
        assert json.loads(data)["pdf"]["main_records"]["issues"] == {"confirmed_generation_unavailable": 1}


def test_disabled_opt_in_keeps_legacy_semantics(lane):
    work, task, settings, producer = lane
    producer.DOCUMENT_OPERATIONS_VERSION = 1
    settings["processors"]["pdf"].pop("require_confirmed_generation")
    task.write_text(yaml.safe_dump(settings), encoding="utf-8")
    result = ApplicationService(task).run()
    assert result["pdf"]["result"]["input_selection"] == "legacy_directory_scan"
    assert _pages(work, result["run_id"]) == ["LEGACY writable PDF database"]
    assert not (work / "pdf/db/confirmed-v1").exists()
    from omnicrawler.core.config import load_config

    assert "require_confirmed_generation" not in load_config(task).section("processors")["pdf"]


def test_opt_in_refuses_legacy_before_extract(lane):
    work, task, _, producer = lane
    producer.DOCUMENT_OPERATIONS_VERSION = 1
    with pytest.raises(RuntimeError, match="未运行旧版回退"):
        ApplicationService(task).run()
    assert not _pages(work) and producer.calls == []

def test_native_unsigned_producer_boundary(lane, monkeypatch):
    """Local source compatibility witness, not signed admission/integration."""
    import importlib.util
    import os
    import sys

    raw = os.environ.get("OMNI_TEST_CONFIRMED_PDF_WORKBENCH")
    if not raw:
        pytest.skip("Set OMNI_TEST_CONFIRMED_PDF_WORKBENCH to the matching unsigned candidate source")
    work, task, settings, _ = lane
    package = Path(raw).resolve()
    spec = importlib.util.spec_from_file_location("_oc_k14_local_producer", package / "plugin.py")
    assert spec is not None and spec.loader is not None
    plugin = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(package))
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(task.parent))
    monkeypatch.setenv("PDFX_LLM_PROVIDER", "disabled")
    before = {key: sys.modules.pop(key) for key in list(sys.modules)
              if key == "omnicrawler_docs" or key.startswith("omnicrawler_docs.")}
    spec.loader.exec_module(plugin)
    monkeypatch.setattr(document_facade, "require_document", lambda op: plugin)
    try:
        a = ApplicationService(task).run()
        assert a["status"] == "succeeded", a
        assert a["pdf"]["main_records"]["records"] == 1
        assert _pages(work, a["run_id"])[0].startswith("Owned report")
        a_generation = a["pdf"]["result"]["confirmed_generation"]
        base = work / "pdf/db/confirmed-v1"
        pointer_before = (base / "current.json").read_bytes()
        installed_output = (work / "output/records.jsonl").read_bytes()

        run_operation = plugin.run_operation

        def stop_at_ingest(operation, payload):
            if operation == "pdf.extract":
                kwargs = payload["kwargs"]
                callback = kwargs.get("callback")
                original_stop = kwargs.get("should_stop")
                requested_stop = False

                def on_progress(stage, values):
                    nonlocal requested_stop
                    if stage == "ingest":
                        requested_stop = True
                    if callback is not None:
                        callback(stage, values)

                kwargs.update(callback=on_progress, should_stop=lambda: requested_stop or bool(
                    original_stop is not None and original_stop()))
            return run_operation(operation, payload)

        settings["source"]["local_files"] = ["retry.pdf"]
        task.write_text(yaml.safe_dump(settings), encoding="utf-8")
        monkeypatch.setattr(plugin, "run_operation", stop_at_ingest)
        b = ApplicationService(task).run()
        assert b["status"] == "cancelled", b
        assert not b["pdf"]["result"].get("confirmed_generation")
        assert _pages(work, b["run_id"]) == []
        assert (base / "current.json").read_bytes() == pointer_before
        assert (work / "output/records.jsonl").read_bytes() == installed_output

        monkeypatch.setattr(plugin, "run_operation", run_operation)
        c = ApplicationService(task).run()
        assert c["status"] == "succeeded", c
        assert c["pdf"]["result"]["confirmed_generation"] != a_generation
        assert c["pdf"]["main_records"]["records"] == 1
        assert _pages(work, c["run_id"])[0].startswith("Owned report")
    finally:
        for key in list(sys.modules):
            if key == "omnicrawler_docs" or key.startswith("omnicrawler_docs."):
                sys.modules.pop(key)
        sys.modules.update(before)


def test_opt_in_rejects_developer_policy_before_plugin_discovery(lane, monkeypatch):
    _, task, _, producer = lane

    def no_load(*args, **kwargs):
        pytest.fail("confirmed PDF reached a developer-mode plugin before rejecting it")

    monkeypatch.setenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "developer")
    monkeypatch.setattr(document_facade, "require_document", no_load)
    with pytest.raises(RuntimeError, match="不能在开发者模式运行"):
        ApplicationService(task).run()
    assert producer.calls == []


def test_confirmed_signature_gate_rejects_developer_without_reading_plugin(lane, monkeypatch):
    _, task, _, _ = lane
    monkeypatch.setenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "developer")
    with pytest.raises(RuntimeError, match="不能在开发者模式运行"):
        document_facade._verify_plugin_signature_gate(task.parent / "does-not-exist.py", confirmed=True)


def test_confirmed_host_config_reads_never_request_legacy_bridge(lane):
    _, task, _, producer = lane
    ApplicationService(task).run()
    assert producer.config_modes
    assert all(mode is True for mode in producer.config_modes)


def test_confirmed_v3_only_cannot_ignore_config_mode(lane):
    work, task, _, producer = lane
    producer.DOCUMENT_CONFIRMED_CONFIG_VERSION = False
    with pytest.raises(RuntimeError, match="未运行旧版回退"):
        ApplicationService(task).run()
    assert producer.config_modes == []
    assert producer.calls == [] and (not (work / "state.sqlite3").exists() or not _pages(work))


@pytest.mark.parametrize("extra", [
    {"skip_ocr": False},
    {"ocr_backend": "tesseract"},
    {"ocr_component": "fixture-ocr"},
])
def test_confirmed_conflicting_host_ocr_settings_fail_before_loading(lane, extra):
    work, task, settings, producer = lane
    settings["processors"]["pdf"].update(extra)
    task.write_text(yaml.safe_dump(settings), encoding="utf-8")
    with pytest.raises(ValueError, match="不得配置 OCR"):
        ApplicationService(task).run()
    assert producer.config_modes == []
    assert producer.calls == [] and not (work / "state.sqlite3").exists()


@pytest.mark.parametrize("command", ["status", "export", "apply-review"])
def test_confirmed_cli_refuses_developer_before_discovery(monkeypatch, command):
    monkeypatch.setenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "developer")

    def no_discovery(*args, **kwargs):
        pytest.fail("developer mode reached PDF package discovery")

    monkeypatch.setattr(document_facade, "_plugin_dir", no_discovery)
    with pytest.raises(RuntimeError, match="不能在开发者模式运行"):
        document_facade.pdf_main(["--config", "not-read.yaml", command, "--confirmed"])


def test_cli_config_mode_is_opt_in_and_restored(tmp_path, monkeypatch):
    producer = Producer(tmp_path)
    project = tmp_path / "project.yaml"
    project.write_text("fixture only", encoding="utf-8")
    payload_path = str(project)
    loaded = []

    def operation(name, payload):
        loaded.append((name, payload))
        if name == "pdf.load_config":
            return SimpleNamespace(work_dir=tmp_path / "work", output_dir=tmp_path / "output",
                                   database=tmp_path / "project.sqlite3")
        return {"ok": True}

    producer.run_operation = operation
    monkeypatch.setattr(document_facade, "require_document", lambda name: producer)
    document_facade.pdf_main(["--config", payload_path, "status", "--confirmed"])
    assert loaded[0] == ("pdf.load_config", {"config_path": payload_path, "confirmed": True})
    assert loaded[1] == ("pdf.cli", {"argv": ["--config", payload_path, "status", "--confirmed"]})
    loaded.clear()
    monkeypatch.setenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "developer")
    document_facade.pdf_main(["--config", payload_path, "status"])
    assert loaded[0] == ("pdf.load_config", {"config_path": payload_path})
    assert loaded[1] == ("pdf.cli", {"argv": ["--config", payload_path, "status"]})


@pytest.mark.parametrize("cli", [
    ["--config", "ignored", "status", "--c"],
    ["status", "--conf", "--config", "ignored"],
    ["--config=ignored", "export", "--confirme"],
    ["apply-review", "--confirmed=1", "--config", "ignored"],
    ["--config", "status", "status", "--confirm", "--file", "ignored"],
])
def test_confirmed_cli_requires_exact_option_before_plugin_discovery(cli, monkeypatch):
    def no_discovery(*args, **kwargs):
        pytest.fail("noncanonical confirmed CLI token reached a plugin")

    monkeypatch.setattr(document_facade, "_plugin_dir", no_discovery)
    with pytest.raises(ValueError, match="--confirmed"):
        document_facade.pdf_main(cli)


def test_legacy_config_alias_and_option_like_filename_not_turned_into_confirmed(monkeypatch):
    observed = []

    def ordinary(values, **kwargs):
        observed.append((values, kwargs))

    monkeypatch.setattr(document_facade, "_run_pdf_cli", ordinary)
    for values in (["--conf", "status", "doctor"],
                   ["--config=--confirmed", "status"],
                   ["--config", "ordinary", "apply-review", "--file=--confirmed.csv"]):
        document_facade.pdf_main(values)
        assert observed[-1] == (values, {})


@pytest.mark.parametrize("args", [
    ["status", "--confirmed"],
    ["--config=builtin:generic", "status", "--confirmed"],
    ["--config=does-not-exist.yaml", "export", "--confirmed"],
    ["--config=a", "export", "--confirmed", "--config=b"],
    ["pdf-process", "--confirmed", "--config=b"],
])
def test_confirmed_cli_requires_one_explicit_existing_project_before_discovery(args, monkeypatch):
    def no_discovery(*args, **kwargs):
        pytest.fail("missing explicit confirmed project reached a plugin")

    monkeypatch.setattr(document_facade, "_plugin_dir", no_discovery)
    with pytest.raises(ValueError, match="(已存在|仅用于)"):
        document_facade.pdf_main(args)


@pytest.mark.parametrize("decision", ["omitted", "missing"])
def test_confirmed_host_needs_existing_explicit_project_before_creation(lane, decision):
    work, task, settings, producer = lane
    pdf = settings["processors"]["pdf"]
    if decision == "omitted":
        pdf.pop("project_config")
    else:
        pdf["project_config"] = "does-not-exist.yaml"
    task.write_text(yaml.safe_dump(settings), encoding="utf-8")
    with pytest.raises(ValueError, match="project_config"):
        ApplicationService(task).run()
    assert not work.exists() and producer.config_modes == [] and producer.calls == []


def test_confirmed_runtime_direct_entry_cannot_auto_create_project(lane):
    work, task, _, producer = lane
    from omnicrawler.core.config import load_config
    from omnicrawler.pipeline_ops.pdf_integration import ensure_pdf_project

    config = load_config(task)
    config.section("processors")["pdf"].pop("project_config")
    with pytest.raises(ValueError, match="project_config"):
        ensure_pdf_project(config)
    assert not work.exists() and producer.config_modes == [] and producer.calls == []


def test_exact_confirmed_with_top_level_config_alias_refuses_before_loading(tmp_path, monkeypatch):
    project = tmp_path / "project.yaml"
    project.write_text("fixture only", encoding="utf-8")

    def no_discovery(*args, **kwargs):
        pytest.fail("mixed confirmed config arguments reached a plugin")

    monkeypatch.setattr(document_facade, "_plugin_dir", no_discovery)
    with pytest.raises(ValueError, match="完整写为 --config"):
        document_facade.pdf_main(["--config", str(project), "--conf=other.yaml", "status", "--confirmed"])


@pytest.mark.parametrize("markers", [
    "",
    "DOCUMENT_OPERATIONS_VERSION = 3\nDOCUMENT_CONFIRMED_CONFIG_VERSION = True\n",
    "DOCUMENT_OPERATIONS_VERSION = 3\nDOCUMENT_CONFIRMED_CONFIG_VERSION = get_version()\n",
    "DOCUMENT_OPERATIONS_VERSION = 3\nDOCUMENT_CONFIRMED_CONFIG_VERSION = 1\n"
    "DOCUMENT_CONFIRMED_CONFIG_VERSION = 1\n",
])
def test_confirmed_requires_literal_protocol_in_verified_bytes_before_import(tmp_path, monkeypatch, markers):
    entry = tmp_path / "plugin.py"
    package = tmp_path / "omnicrawler_docs"
    package.mkdir()
    (package / "__init__.py").write_text("raise AssertionError('package import reached')\n", encoding="utf-8")
    entry.write_text("DOCUMENT_OPERATIONS_VERSION = 3\nDOCUMENT_CONFIRMED_CONFIG_VERSION = 1\n",
                     encoding="utf-8")
    project = tmp_path / "project.yaml"
    project.write_text("fixture only", encoding="utf-8")
    seen = []

    def verified(path, *, confirmed=False):
        seen.append((path, confirmed))
        return (markers + "raise AssertionError('entry execution reached')\n").encode()

    monkeypatch.setattr(document_facade, "_plugin_dir", lambda: tmp_path)
    monkeypatch.setattr(document_facade, "_verify_plugin_signature_gate", verified)
    monkeypatch.setenv("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "strict")
    with pytest.raises(document_facade.ConfirmedConfigUnavailableError):
        document_facade.pdf_main(["--config", str(project), "status", "--confirmed"])
    assert seen == [(entry, True)]
