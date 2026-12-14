"""Offline source cancellation and separate DILA review. No GUI or live-site coverage."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from omnicrawler.cli import main
from omnicrawler.core.archived_source import read_archived_source
from omnicrawler.core.models import CrawlRequest
from omnicrawler.services.application_service import ApplicationService
from tools.child_env import utf8_env

from .test_dila_tender_review import _BASE, _IDS, _xml


def _collector(config: Path, *args: str) -> None:
    # An independent CLI process controls the active run. No signal injection or sleep.
    subprocess.run(
        [sys.executable, "-B", "-m", "omnicrawler", *args, "-c", str(config)],
        cwd=config.parent, env=utf8_env({"PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")}),
        capture_output=True, encoding="utf-8", timeout=60, check=True,
    )


def _snapshot(paths):
    return {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}


def _capture(root: Path, status: str, names: list[str]):
    work = root / "work"
    uri = (work / "state.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        run = db.execute("SELECT run_id,status FROM runs ORDER BY rowid DESC LIMIT 1").fetchone()
        assert run["status"] == status
        params = (run["run_id"],)
        receipts = db.execute("SELECT * FROM responses WHERE run_id=? ORDER BY id", params).fetchall()
        queue = db.execute("SELECT id,fingerprint,status,attempts,claimed_at FROM frontier ORDER BY id").fetchall()
        checkpoints = {row[0]: json.loads(row[1]) for row in db.execute(
            "SELECT stage,payload_json FROM stage_checkpoints WHERE run_id=? AND stage=idempotency_key "
            "AND stage IN ('setup','crawl') AND status='succeeded'", params)}
    plan = checkpoints["setup"]["execution_plan"]
    budget = checkpoints["crawl"]["submission_budget"]
    assert plan["max_pages"] == plan["max_requests"] == budget["maximum"] == 3
    assert budget["submitted"] == checkpoints["crawl"]["processed"] == len(receipts) == len(names)
    assert budget["interrupted"] is (status == "cancelled")
    assert all(item["attempts"] == 0 for item in queue)  # No failed retries; not a count of successful claims.
    for row, name in zip(receipts, names, strict=True):
        path = root / name
        assert row["url"] == row["final_url"] == path.as_uri() and row["status_code"] == 200
        assert row["request_fingerprint"] == CrawlRequest(path.as_uri()).fingerprint
        suffix = mimetypes.guess_extension(row["content_type"])
        assert suffix == ".xml" or (row["content_type"] == "application/xml" and suffix == ".xsl")
        response, _ = read_archived_source(work / "raw", work, dict(row), 2 * 1024 * 1024,
                                           label="XML", suffixes={suffix})
        assert response.body == path.read_bytes()
        # Hand the verified bytes to a new, explicitly selected local input. Do not rename the archive.
        with (root / "verified" / name).open("xb") as output:
            output.write(response.body)
    return run["run_id"], checkpoints["setup"], queue


def _review(capsys, *args: str):
    capsys.readouterr()
    main(["delivery", "tender-review", *args])
    return json.loads(capsys.readouterr().out)


def _publish(capsys, path: Path, output: Path, *previous: str):
    args = (str(path), *previous)
    preview = _review(capsys, *args)
    assert preview["status"] == "ready_for_review" and preview["affected_lots"] == ["LOT-0002"]
    receipt = _review(capsys, *args, "--confirm", preview["confirm_sha256"], "--with-baseline", "--output", str(output))
    data = output.read_bytes()
    assert receipt["sha256"] == hashlib.sha256(data).hexdigest()
    rows = json.loads(data)["records"]
    assert len(rows) == 3
    return ("--previous-input", str(path), "--previous-sha256", receipt["sha256"]), {r["key"][-1]: r for r in rows}


@pytest.mark.e2e
def test_local_correction_stops_before_claim_then_resumes_into_a_separate_review(tmp_path: Path, capsys) -> None:
    mime = mimetypes.guess_type("notice.xml")[0]
    suffix = mimetypes.guess_extension(mime) if mime else None
    if (mime, suffix) not in {("text/xml", ".xml"), ("application/xml", ".xml"), ("application/xml", ".xsl")}:
        pytest.skip("This host cannot write a supported XML archive suffix for a local .xml file")
    root = tmp_path.resolve()
    (root / "verified").mkdir()
    third = (_xml(1).replace("31-102", "31-103").replace("31-101", "31-102")
             .replace(_IDS[1], "aabbccdd-1111-2222-3333-0123456789ab").replace(_IDS[0], _IDS[1])
             .replace("2031-07-02", "2031-07-03").replace("2031-07-22", "2031-07-25"))
    names = ["31-101.xml", "31-102.xml", "31-103.xml"]
    for name, data in zip(names, [_xml(0), _xml(1), third], strict=True):
        (root / name).write_bytes(data.encode())
    config = root / "job.yaml"

    def declare(files):
        config.write_text(json.dumps({
            "project": {"name": "review", "task_id": "review-source", "workspace": "work"},
            "source": {"kind": "file", "local_files": files}, "storage": {"working_records_enabled": True},
            "incremental": {"archive_raw": True}, "plugins": {"paths": [], "enabled_market_plugins": []},
            "extract": {"mode": "text"}, "updates": {"enabled": False},
            "crawl": {"max_depth": 0, "concurrency": 1, "max_pages": 3, "max_requests": 3},
            "outputs": {"jsonl": True, "csv": True, "xlsx": False},
        }), encoding="utf-8")

    def recipe(count):
        path = root / f"recipe-{count}.json"
        # Public-shaped synthetic identifiers are used by the offline reviewer only, never as crawl URLs.
        path.write_text(json.dumps({
            "notices": [{"file": f"verified/{name}", "source": f"{_BASE}0{i}/{name}"}
                        for i, name in enumerate(names[:count], 1)],
            "rule": {"selector": "time.reception-des-offres"}, "lots": ["LOT-0002"],
        }), encoding="utf-8")
        return path

    declare(names[:2])
    _collector(config, "run")
    _, _, initial = _capture(root, "succeeded", names[:2])
    prior = root / "prior.json"
    baseline = recipe(2)
    previous, before = _publish(capsys, baseline, prior)
    frozen = _snapshot([prior, baseline, *(root / "verified").iterdir(), *(root / "work/raw").iterdir(), *root.glob("*.xml")])
    exports = _snapshot([root / "work/output" / f"records.{fmt}" for fmt in ("jsonl", "csv")])

    # The operator supplies a third file, not an automatic discovery rule. Keep this declaration across resume.
    declare(names[2:])
    stopped = []

    def stop(event, info):
        if event == "working_run_started":
            _collector(config, "control", "stop")
            stopped.append(info["run_id"])

    cancelled = ApplicationService(config).run(callback=stop)
    first, setup, pending = _capture(root, "cancelled", [])
    assert stopped == [first] == [cancelled["run_id"]] and setup["resume"] is False
    assert len(pending) == 3 and pending[:2] == initial and pending[2]["status"] == "pending"
    assert pending[2]["claimed_at"] is None
    assert _snapshot(exports) == exports and _snapshot(frozen) == frozen

    _collector(config, "resume")
    second, resumed, done = _capture(root, "succeeded", names[2:])
    assert first != second and resumed["resume"] is True
    assert setup["execution_plan"] == resumed["execution_plan"] and setup["config_sha256"] == resumed["config_sha256"]
    assert len(done) == 3 and done[:2] == initial and all(row["status"] == "done" for row in done)
    assert done[2]["claimed_at"] is not None and done[2][:2] == pending[2][:2]
    assert done[2]["fingerprint"] == CrawlRequest((root / names[2]).as_uri()).fingerprint

    current, updated = recipe(3), root / "updated.json"
    accepted, after = _publish(capsys, current, updated, *previous)
    assert [key for key in before if before[key] != after[key]] == ["LOT-0002"]
    assert before["LOT-0002"]["fields"]["wall_deadline"]["value"] == "2031-07-22T14:00:00"
    assert after["LOT-0002"]["fields"]["wall_deadline"]["value"] == "2031-07-25T14:00:00"
    delivered = _snapshot([current, updated, *(root / "verified").iterdir(), *(root / "work/raw").iterdir()])
    replay = _review(capsys, str(current), *accepted)
    assert replay["status"] == "no_selected_changes" and not replay["pending_changes"] and "confirm_sha256" not in replay
    assert _snapshot(delivered) == delivered and _snapshot(frozen) == frozen
    assert not list(root.rglob(".revision-*"))
