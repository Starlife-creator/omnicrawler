from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.pipeline_ops.provenance import write_pdf_source_manifest
from omnicrawler.quality.artifact_integrity import verify_artifacts
from omnicrawler.state import StateStore


def _capture(state: StateStore, run: str, root: Path, content: bytes, *, kind: str = "asset") -> None:
    digest = hashlib.sha256(content).hexdigest()
    path = root / "artifacts/pdf" / f"{digest}.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    req = CrawlRequest("https://example.test/document.pdf", kind=kind)
    state.save_artifact(run, FetchResult(req, req.url, 200, {"content-type": "application/pdf"}, content, 0), path)


def _manifest(state: StateStore, run: str | None, root: Path) -> list[dict]:
    receipt = write_pdf_source_manifest(root, state, run_id=run)
    return [json.loads(line) for line in Path(receipt["path"]).read_text(encoding="utf-8").splitlines()]


def test_same_bytes_keep_global_inventory_and_only_actual_fetches_have_run_receipts(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        first = state.start_run("pdf", "config.yaml")
        second = state.start_run("pdf", "config.yaml")
        unvisited = state.start_run("pdf", "config.yaml")
        _capture(state, first, tmp_path, b"version one")
        original = _manifest(state, first, tmp_path)
        _capture(state, second, tmp_path, b"version one")
        _capture(state, second, tmp_path, b"version one")
        assert state.stats(first)["artifacts"] == state.stats(second)["artifacts"] == 1
        assert state.stats()["artifacts"] == 1
        assert state.stats(unvisited)["artifacts"] == 0
        assert verify_artifacts(state, run_id=second)["valid"] == 1
        assert verify_artifacts(state, run_id=unvisited)["total"] == 0
        second_list = _manifest(state, second, tmp_path)
        assert len(second_list) == 1
        assert second_list[0]["crawl_run_id"] == second and second_list[0]["current_run"]
        assert second_list[0]["file_path"] == original[0]["file_path"]
        assert _manifest(state, first, tmp_path) == original
        old = _manifest(state, unvisited, tmp_path)
        assert len(old) == 1 and old[0]["current_run"] is False
        assert old[0]["crawl_run_id"] == first

        _capture(state, second, tmp_path, b"version two")
        assert state.stats(second)["artifacts"] == 2
        assert state.stats(first)["artifacts"] == 1
        assert state.stats()["artifacts"] == 2
        current = _manifest(state, second, tmp_path)
        assert len(current) == 2 and all(row["current_run"] for row in current)
        history = _manifest(state, first, tmp_path)
        assert {row["sha256"] for row in history if row["current_run"]} == {original[0]["sha256"]}


def test_pdf_manifest_separates_current_verified_bytes_from_history_and_missing(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        old = state.start_run("pdf", "config.yaml")
        run = state.start_run("pdf", "config.yaml")
        unvisited = state.start_run("pdf", "config.yaml")
        _capture(state, old, tmp_path, b"historical")
        _capture(state, old, tmp_path, b"gone before this run")
        _capture(state, run, tmp_path, b"same bytes")
        _capture(state, run, tmp_path, b"same bytes", kind="source")
        _capture(state, run, tmp_path, b"current missing")
        for missing in (b"current missing", b"gone before this run"):
            (tmp_path / "artifacts/pdf" / (hashlib.sha256(missing).hexdigest() + ".pdf")).unlink()

        receipt = write_pdf_source_manifest(tmp_path, state, run_id=run)
        assert receipt["documents"] == 3 and receipt["missing_files"] == 2
        assert receipt["run_evidence"] == {
            "source_receipts": 3, "verified_receipts": 2, "missing_receipts": 1, "distinct_contents": 1,
            "evidence": "file_integrity_only", "site_coverage": "unknown",
        }
        empty = write_pdf_source_manifest(tmp_path, state, run_id=unvisited)
        assert empty["documents"] == 2
        assert empty["run_evidence"]["source_receipts"] == empty["run_evidence"]["distinct_contents"] == 0
        assert write_pdf_source_manifest(tmp_path, state)["run_evidence"] is None


def test_different_requests_for_identical_object_do_not_overwrite_lineage(tmp_path: Path) -> None:
    with StateStore(tmp_path / "state.sqlite3") as state:
        run = state.start_run("pdf", "config.yaml")
        _capture(state, run, tmp_path, b"one")
        _capture(state, run, tmp_path, b"one", kind="source")
        _capture(state, run, tmp_path, b"one", kind="source")
        rows = state.rows("SELECT request_fingerprint FROM run_artifacts WHERE run_id=?", (run,))
        assert len(rows) == len({r["request_fingerprint"] for r in rows}) == 2
        assert state.stats()["artifacts"] == 1


def test_existing_v2_reads_original_run_but_does_not_invent_revisits(tmp_path: Path) -> None:
    db = tmp_path / "state.sqlite3"
    with StateStore(db) as state:
        first = state.start_run("pdf", "config.yaml")
        not_observed = state.start_run("pdf", "config.yaml")
        _capture(state, first, tmp_path, b"one")

    # Simulate the pre-receipt v2 layout, retaining real historical evidence.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DROP VIEW run_artifacts")
        conn.execute("DROP TABLE artifact_run_receipts")

    with StateStore(db) as state:
        assert state.rows("SELECT run_id FROM run_artifacts") == [{"run_id": first}]
        assert not state.rows("SELECT id FROM run_artifacts WHERE run_id=?", (not_observed,))
        _capture(state, not_observed, tmp_path, b"one")
        assert state.rows("SELECT run_id FROM run_artifacts WHERE run_id=?", (not_observed,)) == [
            {"run_id": not_observed},
        ]
        assert state.rows("SELECT run_id FROM artifacts") == [{"run_id": first}]



def test_workspace_move_rebinds_both_actual_copies_of_identical_object(tmp_path: Path) -> None:
    from omnicrawler.services.workspace_import import _rebind_database

    origin = tmp_path / "origin"
    restored = tmp_path / "restored"
    path_one, path_two = origin / "first/x.pdf", origin / "second/x.pdf"
    content = b"same bytes in a different object directory"
    url = "https://example.test/x.pdf"
    fetch = FetchResult(CrawlRequest(url), url, 200, {"content-type": "application/pdf"}, content, 0)
    with StateStore(origin / "state.sqlite3") as state:
        first = state.start_run("pdf", "config.yaml")
        second = state.start_run("pdf", "config.yaml")
        for run, path in ((first, path_one), (second, path_two)):
            path.parent.mkdir(parents=True)
            path.write_bytes(content)
            state.save_artifact(run, fetch, path)

    origin.rename(restored)
    assert not _rebind_database(restored / "state.sqlite3", restored, restored, str(origin), {})
    with StateStore(restored / "state.sqlite3") as state:
        assert verify_artifacts(state, first, workspace=restored)["valid"] == 1
        check = verify_artifacts(state, second, workspace=restored)
        assert check["valid"] == 1
        assert Path(check["items"][0]["path"]) == restored / "second/x.pdf"
