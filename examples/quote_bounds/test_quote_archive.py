"""Synthetic archives through the real local host, then the read-only example command."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import quote_archive as archive
from quote_demo import local_task
from quote_sample import bind, data, encode, unchanged

from omnicrawler.services.application_service import ApplicationService


def _cli(*args):
    return subprocess.run([sys.executable, "-B", str(Path(archive.__file__)), *map(str, args)],
                          capture_output=True, check=False, timeout=30)


def _pair(root, fault="", capacities=(4, 3), profile=None):
    task = root / "quote.yaml"
    task.write_bytes(profile or json.dumps(local_task()).encode())
    f = data(capacities)
    for row in [*f.terms, *f.prices]:
        row.update(case="local_quotes_v1", buyer="public", sku="sample-112", variant="small")
    records = []
    for turn in range(2):
        if turn == 1:
            q = f.prices[0]
            if fault == "changed":
                f.prices[99].update(shipping="12000", total="512000")
            elif fault == "rebundled":
                f.prices.reverse()
            elif fault == "missing":
                f.prices.pop()
            elif fault == "stale":
                q["expires"] = (f.start - timedelta(minutes=1)).isoformat()
            elif fault == "malformed":
                q.pop("fee")
            elif fault == "sku":
                q["sku"] = "wrong_item"
            elif fault == "manifest":
                f.terms[0]["stock"] = "2"
        frame = bind(f.terms, f.prices)
        (root / "manifest.json").write_bytes(encode(frame.terms))
        (root / "quotes.json").write_bytes(encode(frame.prices))
        run = ApplicationService(task).run()
        assert run["status"] == "succeeded"
        records.append((run["run_id"], frame.quote_hash))
    # No permission to use a mutable current file as a substitute for its original observation.
    (root / "manifest.json").unlink()
    (root / "quotes.json").unlink()
    return root, frame.manifest_hash, *records


def _args(root, msha, first, last):
    return "--root", root, "--manifest-sha256", msha, "--run", *first, "--recheck", *last


def _refused(result, code):
    assert result["diagnostic"] == code and result["status"] == "needs_review"
    assert not result["archive_pair_verified"] and not result["quantity_proven"]
    assert not result["min_price_proven"] and not result["fewest_orders_proven"] and result["witness"] == []


@pytest.mark.parametrize(("fault", "kind", "rc"), [
    ("", "verified", 0), ("changed", "price_changed", 6), ("rebundled", "offers_revised", 8),
    ("malformed", "malformed", 2), ("stale", "stale", 5), ("missing", "missing", 3),
    ("manifest", "detached", 4), ("cut", "truncated", 7),
])
def test_cli_replay_current_file_absent(tmp_path, fault, kind, rc):
    provided = tmp_path / "离线 记录"
    provided.mkdir()
    details = _pair(provided, fault, (101,) if fault == "changed" else (4, 3))
    state = unchanged(tmp_path)
    options = ("--max-work", "1") if fault == "cut" else ()
    out = _cli(*_args(*details), *options)
    assert out.returncode == rc, out.stderr
    report = json.loads(out.stdout)
    assert report["diagnostic"] == kind
    assert not report["source_authenticated"] and not report["purchase_authorized"] and not report["funds_authorized"]
    assert report["network_requests"] == report["cart_changes"] == report["orders_placed"] == 0
    if fault in ("malformed", "stale", "manifest"):
        _refused(report, kind)
    else:
        assert report["archive_pair_verified"] and len(report["jsonl_receipts"]) == 2
        if fault == "changed":
            assert report["price_changed"] and report["prior_superseded"] and report["units"] == 98
            assert report["total_minor"] == 497000 and report["quantity_proven"]
        elif fault in ("cut", "missing"):
            assert report["status"] == "lower_bound_only" and not report["quantity_proven"]
            assert not report["min_price_proven"] and report["quantity_ceiling"] == 7
            assert report["search_cut"] == (fault == "cut")
        else:
            assert report["status"] == "finite_optimum" and report["units"] == 7 and report["orders"] == 2
            assert not report["price_changed"] and report["prior_superseded"] == (fault == "rebundled")
    assert unchanged(tmp_path) == state


def test_profile_and_pins(tmp_path):
    profile = _cli("--print-task")
    assert profile.returncode == 0 and json.loads(profile.stdout) == local_task()
    root, msha, first, last = _pair(tmp_path, profile=profile.stdout)
    state = unchanged(root)
    receipt = archive.check(root, msha, first, last)
    assert receipt["quantity_proven"] and receipt["request"]["sku"] == "sample-112"
    bad_hash = "1" * 64
    for wrong in ((root, bad_hash, first, last), (root, msha, (first[0], bad_hash), last),
                  (root, msha, first, (last[0], bad_hash)), (root, msha, last, first)):
        _refused(archive.check(*wrong), "detached")
    _refused(archive.check(root, msha, ("0" * 32, first[1]), last), "missing")
    _refused(archive.check(root / "missing", msha, first, last), "missing")
    for wrong in ((Path("."), msha, first, last), (root / ".." / root.name, msha, first, last),
                  (root, msha, first, first), (root, "no", first, last)):
        _refused(archive.check(*wrong), "malformed")
    for key, value in (("max_work", 0), ("max_work", 2_000_001), ("timeout_ms", 0), ("timeout_ms", 15001)):
        _refused(archive.check(root, msha, first, last, **{key: value}), "malformed")
    assert unchanged(root) == state


@pytest.mark.parametrize("fault", ["removed", "moved", "path", "task", "different", "no_approval", "missing_body",
                                   "jsonl", "records", "failed", "commit", "observed", "extra", "timing"])
def test_not_a_valid_pair(tmp_path, fault):
    details = _pair(tmp_path)
    run = details[-1][0]
    with closing(sqlite3.connect(tmp_path / "work/state.sqlite3")) as db, db:
        body = Path(db.execute("SELECT raw_path FROM responses WHERE run_id=? LIMIT 1", (run,)).fetchone()[0])
        if fault == "removed":
            (tmp_path / "quote.yaml").unlink()
        elif fault == "moved":
            db.execute("UPDATE responses SET final_url='other' WHERE run_id=?", (run,))
        elif fault == "path":
            db.execute("UPDATE responses SET raw_path=? WHERE run_id=?", (str(tmp_path / "other.json"), run))
        elif fault == "task":
            (tmp_path / "quote.yaml").write_text("{}", encoding="utf-8")
        elif fault == "different":
            body.write_bytes(b"[{}]")
        elif fault == "no_approval":
            db.execute("DELETE FROM stage_checkpoints WHERE stage='setup' AND run_id=?", (run,))
        elif fault == "missing_body":
            body.unlink()
        elif fault == "jsonl":
            db.execute("UPDATE stage_checkpoints SET payload_json='{}' WHERE stage='export_input' AND run_id=?", (run,))
        elif fault == "records":
            db.execute("UPDATE records SET evidence_json='{}' WHERE run_id=?", (run,))
        elif fault == "failed":
            db.execute("UPDATE runs SET status='failed' WHERE run_id=?", (run,))
        elif fault == "commit":
            db.execute("DELETE FROM export_commits WHERE run_id=?", (run,))
        elif fault == "observed":
            db.execute("DELETE FROM stage_checkpoints WHERE stage='record_observation' AND run_id=?", (run,))
        elif fault == "extra":
            db.execute("INSERT INTO runs SELECT 'new',project_name,config_path,started_at,finished_at,status,summary_json "
                       "FROM runs WHERE run_id=?", (run,))
        else:
            db.execute("UPDATE stage_checkpoints SET updated_at='2020-01-01T00:00:00Z' "
                       "WHERE stage='export_input' AND run_id=?", (run,))
    state = unchanged(tmp_path)
    _refused(archive.check(*details), "missing" if fault in ("removed", "missing_body") else "detached")
    assert unchanged(tmp_path) == state


def test_expired_reader_budget_never_releases(tmp_path, monkeypatch):
    details = _pair(tmp_path)
    state = unchanged(tmp_path)
    ticks = iter((0, 1))
    monkeypatch.setattr(archive, "monotonic", lambda: next(ticks, 2))
    _refused(archive.check(*details, timeout_ms=1), "timed_out")
    assert unchanged(tmp_path) == state


def test_pin_both_before_loading_any_archive(tmp_path, monkeypatch):
    root, msha, first, last = _pair(tmp_path)

    def unexpected(*args):
        raise AssertionError("raw opened before both approved source digests matched")

    monkeypatch.setattr(archive, "_frame", unexpected)
    _refused(archive.check(root, msha, first, (last[0], "e" * 64)), "detached")


def test_read_time_expiry_does_not_reissue_old_optimum(tmp_path, monkeypatch):
    args = _pair(tmp_path)

    class Later:
        @staticmethod
        def now(zone):
            return datetime.now(zone) + timedelta(hours=2)

    monkeypatch.setattr(archive, "datetime", Later)
    _refused(archive.check(*args), "stale")


def test_quote_must_belong_to_approved_request(tmp_path):
    _refused(archive.check(*_pair(tmp_path, "sku")), "malformed")


@pytest.mark.parametrize("fault", ["absent", "invalid", "wrong_type"])
def test_requires_export_input_marker(tmp_path, fault):
    args = _pair(tmp_path)
    params = (args[-1][0],)
    with closing(sqlite3.connect(tmp_path / "work/state.sqlite3")) as db, db:
        clause = " WHERE stage='export_input' AND run_id=?"
        row = db.execute("SELECT payload_json FROM stage_checkpoints" + clause, params).fetchone()
        value = json.loads(row[0])
        value.pop("fingerprint")
        if fault != "absent":
            value["fingerprint"] = "not-valid" if fault == "invalid" else 32
        db.execute("UPDATE stage_checkpoints SET payload_json=?" + clause, (json.dumps(value), *params))
    before = unchanged(tmp_path)
    _refused(archive.check(*args), "detached")
    assert unchanged(tmp_path) == before


@pytest.mark.parametrize("fault", [
    "archive", "same_size", "manifest", "profile", "database", "-shm", "-wal", "-journal", "restore",
])
def test_changed_during_math_cannot_publish(tmp_path, fault, monkeypatch):
    args = _pair(tmp_path)
    db = tmp_path / "work/state.sqlite3"
    objects = {p.stem.split("_")[-1]: p for p in (tmp_path / "work/raw").glob("*.json")}
    original = archive.solve
    observed: list[dict[str, tuple[str, int]]] = []

    def change_once(*pos, **kwargs):
        if not observed:
            if fault in ("archive", "same_size", "manifest"):
                obj = objects[(args[1] if fault == "manifest" else args[-1][1])[:12]]
                content, meta = obj.read_bytes(), obj.stat()
                if fault == "same_size":
                    obj.write_bytes(content.replace(b"sample-112", b"sample-113"))
                    os.utime(obj, ns=(meta.st_atime_ns, meta.st_mtime_ns))
                else:
                    obj.write_bytes(content + b"\n")
            elif fault == "profile":
                (tmp_path / "quote.yaml").write_bytes(b"{}")
            elif fault == "database":
                stamp = db.stat().st_mtime_ns - 2_000_000_000
                os.utime(db, ns=(stamp, stamp))
            else:
                target = (db.with_name(f".{db.name}.restore.pending.json") if fault == "restore"
                          else db.with_name(db.name + fault))
                target.write_bytes(b"pending")
            observed.append(unchanged(tmp_path))
        return original(*pos, **kwargs)

    monkeypatch.setattr(archive, "solve", change_once)
    report = archive.check(*args)
    assert len(observed) == 1 and unchanged(tmp_path) == observed[0]
    _refused(report, "detached")
    assert "units" not in report and "jsonl_receipts" not in report
