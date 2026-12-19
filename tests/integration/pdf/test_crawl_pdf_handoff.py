"""The local object store, PDF workbench handoff and later export share one location."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from omnicrawler.services import document_facade
from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.offline_demo import _build_report_pdf


def _task(tmp_path: Path, object_root: str) -> tuple[Path, Path, Path]:
    pytest.importorskip("reportlab")
    input_pdf = tmp_path / "Quarterly.PDF"
    _build_report_pdf(input_pdf)
    workspace = tmp_path / "workspace"
    expected_dir = workspace / object_root / "artifacts" / "pdf"
    task = tmp_path / "task.yaml"
    task.write_text(yaml.safe_dump({
        "project": {"name": "PDF handoff", "root": ".", "workspace": str(workspace)},
        "source": {"kind": "file", "local_files": [input_pdf.name]},
        "storage": {"objects": {"local_directory": object_root}},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "download": {"enabled": True, "extensions": [".pdf"], "verified_pdf_manifest": True},
        "processors": {"pdf": {"enabled": True, "skip_ocr": True}},
        "outputs": {"csv": False, "jsonl": False, "xlsx": False},
    }), encoding="utf-8")
    return task, input_pdf, expected_dir


@pytest.mark.parametrize("selection,expected", [
    ("current_verified_batch", 1), ("legacy_directory_scan", 2), (None, 2),
])
def test_pdf_input_count_uses_negotiated_scope_not_unrelated_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selection: str | None, expected: int,
) -> None:
    from omnicrawler.core.config import load_config
    from omnicrawler.core.models import CrawlRequest, FetchResult
    from omnicrawler.pipeline_ops import pdf_integration
    from omnicrawler.state import StateStore

    task, source, root = _task(tmp_path, ".")
    cfg = load_config(task)
    cfg.raw["processors"]["pdf"]["main_records"] = "pages"
    root.mkdir(parents=True)
    chosen = root / "chosen.pdf"
    chosen.write_bytes(source.read_bytes())
    (root / "unrelated.PDF").write_bytes(b"not selected")
    project = SimpleNamespace(input_dir=root, database=cfg.workspace / "state.db",
                              work_dir=cfg.workspace, output_dir=cfg.workspace)
    monkeypatch.setattr(pdf_integration, "_resolve_pdf_project", lambda _cfg, **_kwargs: (task, False, root))
    monkeypatch.setattr(document_facade, "load_pdf_config", lambda _path, **_kwargs: project)

    def observe(_path, *, selected_sources, **kwargs):
        assert len(selected_sources) == 2  # Two provenance receipts, one selected file.
        assert {item["file_path"] for item in selected_sources} == {str(chosen)}
        return {"input_selection": selection} if selection else {}

    monkeypatch.setattr(document_facade, "run_pdf_extraction", observe)
    with StateStore(cfg.workspace / "state.sqlite3") as state:
        run_id = state.start_run("pdf", str(task))
        for url in ("https://example.test/en", "https://example.test/fr"):
            req = CrawlRequest(url, kind="asset")
            state.save_artifact(run_id, FetchResult(req, url, 200, {}, chosen.read_bytes(), 0), chosen)
        summary = pdf_integration.run_pdf_pipeline(cfg, state, run_id=run_id)
        assert summary["documents"] == expected
        evidence = summary["source_manifest"]["run_evidence"]
        assert evidence["verified_receipts"] == 2 and evidence["distinct_contents"] == 1


@pytest.mark.parametrize("object_root", [".", "local copies/archive"])
def test_local_pdf_keeps_its_verified_source_at_the_workbench_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, object_root: str,
) -> None:
    task, input_pdf, expected_dir = _task(tmp_path, object_root)
    (expected_dir / "folder.pdf").mkdir(parents=True)
    # Only the external workbench is replaced: check the *already-written* manifest
    # at its documented input directory when the host invokes it, not after export.
    def create_project(_template, project, *, input_dir, **_kwargs):
        project.write_text(str(input_dir), encoding="utf-8")
        return project

    def observe_handoff(project, **_kwargs):
        source_dir = Path(project.read_text(encoding="utf-8"))
        manifest = source_dir / "source_manifest.jsonl"
        return {"input_dir": str(source_dir), "source": json.loads(manifest.read_text(encoding="utf-8"))}

    monkeypatch.setattr(document_facade, "create_project_config", create_project)
    monkeypatch.setattr(document_facade, "run_pdf_extraction", observe_handoff)
    app = ApplicationService(task)
    result = app.run()
    pdf = result["pdf"]
    assert result["status"] == "succeeded" and pdf["documents"] == 1
    assert Path(pdf["result"]["input_dir"]) == expected_dir
    source = pdf["result"]["source"]
    artifact = Path(source["file_path"])
    assert artifact.parent == expected_dir and artifact.read_bytes() == input_pdf.read_bytes()
    assert source["verification"] == "verified_file" and source["source_url"] == input_pdf.as_uri()
    assert source["sha256"] == hashlib.sha256(input_pdf.read_bytes()).hexdigest()
    assert source["crawl_run_id"] == result["run_id"] and source["current_run"]
    manifest = expected_dir / "source_manifest.jsonl"
    assert Path(pdf["source_manifest"]["path"]) == Path(result["pdf_delivery"]["path"]) == manifest

    # The standalone export command uses this same application boundary. Refresh the
    # receipt rather than letting it pass by leaving the previous run's file untouched.
    manifest.write_text("old receipt\n", encoding="utf-8")
    exported = app.export(result["run_id"])
    assert Path(exported["pdf_delivery"]["path"]) == manifest
    assert exported["pdf_delivery"]["run_evidence"] == result["pdf_delivery"]["run_evidence"]
    assert exported["pdf_delivery"]["run_evidence"]["verified_receipts"] == 1
    assert json.loads(manifest.read_text(encoding="utf-8")) == source
    if object_root != ".":
        assert not (tmp_path / "workspace/artifacts/pdf/source_manifest.jsonl").exists()


@pytest.mark.parametrize("chosen_names", [(), ("nested/appendix.PdF", "cover.PDF")])
def test_existing_project_input_is_preserved_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, chosen_names: tuple[str, ...],
) -> None:
    task, input_pdf, download_dir = _task(tmp_path, "copies")
    workspace = tmp_path / "workspace"
    # Location written by older host versions (or chosen independently by a user).
    chosen = workspace / "copies/pdf"
    chosen.mkdir(parents=True)
    for name in chosen_names:
        (chosen / name).parent.mkdir(parents=True, exist_ok=True)
        (chosen / name).write_bytes(input_pdf.read_bytes())
    original_manifest = chosen / "source_manifest.jsonl"
    original_manifest.write_text('{}\n', encoding="utf-8")
    project = workspace / "pdf/project.yaml"
    project.parent.mkdir(parents=True)
    settings = yaml.safe_dump({"input_dir": str(chosen)})
    project.write_text(settings, encoding="utf-8")

    def load_project(path):
        assert path == project
        return SimpleNamespace(input_dir=Path(yaml.safe_load(path.read_text(encoding="utf-8"))["input_dir"]))

    calls = []

    def record_extraction(path, **_kwargs):
        calls.append(path)
        return {}

    monkeypatch.setattr(document_facade, "load_pdf_config", load_project)
    monkeypatch.setattr(document_facade, "run_pdf_extraction", record_extraction)
    result = ApplicationService(task).run()
    pdf = result["pdf"]
    assert calls == [project] and not pdf["project_created"]
    assert pdf["source_manifest"]["documents"] == 1 and pdf["documents"] == len(chosen_names)
    assert str(chosen) in pdf["message"] and str(download_dir) in pdf["message"]
    assert project.read_text(encoding="utf-8") == settings
    assert original_manifest.read_text(encoding="utf-8") == '{}\n'
