"""Read an explicitly pinned pair of closed local runs. No importing, checking out or refreshing."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

from quote_demo import COST, FLAGS, MAX_WORK, _frame, clock, local_task, require, solve

from omnicrawler.core.config import load_config
from omnicrawler.core.database_lease import pending_restore_path
from omnicrawler.core.models import CrawlRequest
from omnicrawler.security.redaction import redact_log_text
from omnicrawler.services.column_preview import _column_snapshot, _digest
from omnicrawler.services.coverage_inputs import _read as _literal_file
from omnicrawler.services.delivery_views import load_unique_json

_MIB = 1024 * 1024
_SAFE = {**FLAGS, "profile": "local_quotes_v1", "current_market_claim": False, "funds_authorized": False}
_EXIT = {"verified": 0, "malformed": 2, "missing": 3, "detached": 4, "stale": 5, "price_changed": 6,
         "truncated": 7, "offers_revised": 8, "timed_out": 9}


class RefusalError(Exception):
    pass


def _only(ok, reason="detached"):
    if not ok:
        raise RefusalError(reason)


def _version(path, limit=None):
    state = path.lstat()
    _only(not stat.S_ISLNK(state.st_mode) and not (getattr(state, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))
    if limit is None:
        _only(stat.S_ISDIR(state.st_mode))
    else:
        _only(stat.S_ISREG(state.st_mode) and state.st_nlink == 1 and 0 < state.st_size <= limit)
    return state.st_dev, state.st_ino, state.st_size, state.st_mtime_ns, state.st_ctime_ns


def _open_profile(root: Path, pinned, digests):
    _only(root.is_absolute() and len(root.parts) > 1 and not root.anchor.startswith(("//", "\\\\"))
          and all(p not in (".", "..") and ":" not in p for p in root.parts[1:]), "malformed")
    if sys.platform == "win32":
        import ctypes

        _only(len(root.drive) == 2 and ctypes.windll.kernel32.GetDriveTypeW(root.anchor) in (2, 3, 6))
    for p in (*reversed(root.parents), root):
        _version(p)
    _only(root.resolve(strict=True) == root)
    work, task = root / "work", root / "quote.yaml"
    for p in (root, work, work / "raw"):
        pinned[p] = (None, _version(p))
    for p, limit in ((task, 8192), (work / "state.sqlite3", 128 * _MIB)):
        pinned[p] = (limit, _version(p, limit))
    expected = json.dumps(local_task())
    # Do not dispatch user YAML, dynamic references, plugins, or paths. Only compile our fixed literal.
    original = _literal_file(str(task), 8192).encode()
    _only(original in {expected.encode() + end for end in (b"", b"\n", b"\r\n")})
    digests[task] = hashlib.sha256(original).hexdigest()
    config = load_config(task, yaml_text=expected)
    _only(config.workspace == work and config.path == task)
    return config


def _pin_sources(db, config, run, manifest, offers, pinned, digests):
    expected = {(config.path.parent / name).as_uri(): digest
                for name, digest in (("manifest.json", manifest), ("quotes.json", offers))}
    entries = db.execute("SELECT url, final_url, content_sha256, request_fingerprint, raw_path FROM responses "
                         "WHERE run_id=? LIMIT 3", (run,)).fetchall()
    require(len(entries) == 2)
    for url, final, digest, fingerprint, raw in entries:
        require(url == final and expected.pop(url) == digest and fingerprint == CrawlRequest(url).fingerprint)
        obj = config.workspace / "raw" / f"{fingerprint}_{digest[:12]}.json"
        require(raw == str(obj))
        version = (_MIB, _version(obj, _MIB))
        require(pinned.setdefault(obj, version) == version and digests.setdefault(obj, digest) == digest)


def _delivery(db, config, frame, stop):
    """Match every staged row to its source and reconstruct the old JSONL receipt, not today's file."""
    run = frame.run_id
    row, = db.execute(
        "SELECT r.summary_json,e.result_json,e.updated_at,i.payload_json,i.updated_at,x.payload_json "
        "FROM runs r JOIN export_commits e USING(run_id) JOIN stage_checkpoints i USING(run_id,idempotency_key) "
        "JOIN stage_checkpoints x USING(run_id) WHERE r.run_id=? AND e.idempotency_key=? AND e.exporter='default' "
        "AND e.status='succeeded' AND i.stage='export_input' AND i.status='succeeded' "
        "AND x.stage='export' AND x.idempotency_key='step:delivery' AND x.status='succeeded' LIMIT 2",
        (run, run + ":export:default"),
    )
    summary, commit, receipt, step = (load_unique_json(row[i]) for i in (0, 1, 3, 5))
    # This is a format check; historical frontier and global counts are not reconstructed.
    require(receipt.keys() == {"fingerprint", "output_receipts"} and re.fullmatch("[a-f0-9]{64}", receipt["fingerprint"]))
    require(summary["run_id"] == run and summary["status"] == "succeeded"
            and summary["records"] == commit["records"] == len(frame.terms) + len(frame.prices)
            and summary["responses"] == commit["responses"] == 2 and commit["errors"] == 0
            and summary["export"].pop("plugin_exporters") == {} and _digest(summary["export"]) == _digest(commit)
            and commit["files"]["jsonl"] == str(config.workspace / "output" / "records.jsonl")
            and clock(step["started_at"]) <= clock(row[2]) <= clock(row[4]) <= clock(step["finished_at"]))
    expected = Counter(((config.path.parent / name).as_uri(), _digest(v))
                       for name, rows in (("manifest.json", frame.terms), ("quotes.json", frame.prices)) for v in rows)
    digest, size = hashlib.sha256(), 0
    for result in db.execute("SELECT * FROM records WHERE run_id=? ORDER BY created_at,record_id LIMIT 2009", (run,)):
        _only(monotonic() < stop, "timed_out")
        item = dict(result)
        data, evidence = (load_unique_json(item.pop(k)) for k in ("data_json", "evidence_json"))
        key = (item["source_url"], _digest(data))
        require(item["record_type"] == "json_item" and expected[key] > 0)
        expected[key] -= 1
        item.update(source_url=redact_log_text(item["source_url"]), data=data, evidence=evidence)
        line = (json.dumps(item, ensure_ascii=False, allow_nan=False) + os.linesep).encode()
        size += len(line)
        require(size <= 16 * _MIB)
        digest.update(line)
    actual = {"sha256": digest.hexdigest(), "size": size}
    require(not any(expected.values()) and receipt["output_receipts"]["records.jsonl"] == actual)
    return actual


def _closed(database):
    siblings = [database.with_name(database.name + suffix) for suffix in ("-shm", "-wal", "-journal")]
    require(not any(os.path.lexists(p) for p in [*siblings, pending_restore_path(database)]))


@contextmanager
def _read(root, manifest, old, new, stop):
    pinned: dict[Path, tuple[int | None, tuple[int, ...]]] = {}
    digests: dict[Path, str] = {}
    config = _open_profile(root, pinned, digests)
    database = config.workspace / "state.sqlite3"
    _closed(database)
    with _column_snapshot(config) as db:
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 * _MIB)
        db.set_progress_handler(lambda: int(monotonic() >= stop), 2500)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        selected = [new[0], old[0]]
        for run in selected:
            row = db.execute("SELECT status FROM runs WHERE run_id=?", (run,)).fetchone()
            _only(row is not None, "missing")
            require(row[0] == "succeeded")
        require([r[0] for r in db.execute("SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 2")] == selected)
        for run, digest in (old, new):
            _pin_sources(db, config, run, manifest, digest, pinned, digests)
        first, last = (_frame(config, db, run) for run in (old[0], new[0]))
        require(first.cutoff < last.start and first.manifest_hash == last.manifest_hash == manifest
                and first.quote_hash == old[1] and last.quote_hash == new[1])
        receipts = [_delivery(db, config, frame, stop) for frame in (first, last)]
        yield first, last, receipts  # Keep the immutable snapshot through the calculation.
    # Recheck the actual approved archives, not the changeable business inputs. Do not
    # claim stability beyond this check or open other workspace runs to hash their bytes.
    try:
        for path, (limit, version) in pinned.items():
            require(_version(path, limit) == version)
            if limit is not None and path in digests:
                _only(monotonic() < stop, "timed_out")
                require(hashlib.sha256(_literal_file(str(path), limit).encode()).hexdigest() == digests[path])
        require(all(_version(path, limit) == version for path, (limit, version) in pinned.items()))
        _closed(database)
    except OSError as exc:
        raise RefusalError("detached") from exc


def _prices(frame):
    return {(q["shop"], q["qty"]): tuple(q[name] for name in COST) for q in frame.prices}


def _assess(first, last, receipts, max_work, stop):
    for frame in (first, last):
        _only(all(q["manifest_sha256"] == frame.manifest_hash for q in frame.prices))
        _only(all(min(clock(t["deliver_by"]), clock(t["stock_until"])) > frame.cutoff
                  for t in frame.terms), "stale")
    before, after = (solve(frame, max_work, local_archive=True, stop_at=stop) for frame in (first, last))
    _only(monotonic() < stop, "timed_out")
    prior, current = _prices(first), _prices(last)
    changed = any(prior[key] != current[key] for key in prior.keys() & current.keys())
    revised = first.quote_hash != last.quote_hash
    verdict = ("truncated" if after["search_cut"] else "missing" if after["open_quotes"] else
               "price_changed" if changed else "offers_revised" if revised else "verified")
    return {**after, **_SAFE, "archive_pair_verified": True, "diagnostic": verdict,
            "evidence_scope": "two_local_runs_at_readback", "export_input_marker": "format_only",
            "prior_run": first.run_id, "prior_quotes_sha256": first.quote_hash,
            "prior_status": before["status"], "prior_transitions": before["transitions"],
            "prior_superseded": revised, "price_changed": changed, "jsonl_receipts": receipts,
            "recheck": "previous_withdrawn_recomputed" if revised else "same_archive_prices"}


def check(root, manifest, old, new, *, max_work=MAX_WORK, timeout_ms=5000):
    stop = float("inf")
    phase = "malformed"
    try:
        _only(type(timeout_ms) is type(max_work) is int and 1 <= timeout_ms <= 15000 and 1 <= max_work <= MAX_WORK
              and all(re.fullmatch("[a-f0-9]{64}", h) for h in (manifest, old[1], new[1]))
              and all(re.fullmatch("[a-f0-9]{32}", r) for r in (old[0], new[0]))
              and old[0] != new[0], phase)
        stop = monotonic() + timeout_ms / 1000
        phase = "detached"
        with _read(root, manifest, old, new, stop) as (first, last, receipts):
            phase = "malformed"
            result = _assess(first, last, receipts, max_work, stop)
            phase = "detached"
        now = datetime.now(UTC)
        _only(all(min(clock(t["deliver_by"]), clock(t["stock_until"])) > now for t in last.terms)
              and all(min(clock(q["expires"]), clock(q["eta"])) > now for q in last.prices), "stale")
        _only(monotonic() < stop, "timed_out")
        return result
    except RefusalError as exc:
        reason = str(exc)
    except FileNotFoundError:
        reason = "missing"
    except TimeoutError:
        reason = "timed_out"
    except (sqlite3.Error, OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError, OverflowError, IndexError):
        reason = "timed_out" if monotonic() >= stop else phase
    return {**_SAFE, "diagnostic": reason, "status": "needs_review", "archive_pair_verified": False,
            "quantity_proven": False, "min_price_proven": False, "fewest_orders_proven": False, "witness": []}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     epilog="Use --print-task alone for the inert local import profile.")
    if sys.argv[1:] == ["--print-task"]:
        print(json.dumps(local_task()))
        return 0
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--run", required=True, nargs=2, metavar=("RUN_ID", "QUOTES_SHA256"))
    parser.add_argument("--recheck", required=True, nargs=2, metavar=("RUN_ID", "QUOTES_SHA256"))
    parser.add_argument("--max-work", type=int, default=MAX_WORK)
    parser.add_argument("--timeout-ms", type=int, default=5000)
    opts = [arg.split("=")[0] for arg in sys.argv[1:] if arg.startswith("--")]
    if len(set(opts)) != len(opts):
        parser.error("specify each option exactly once")
    args = parser.parse_args()
    result = check(args.root, args.manifest_sha256, args.run, args.recheck, max_work=args.max_work,
                   timeout_ms=args.timeout_ms)
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return _EXIT[result["diagnostic"]]


if __name__ == "__main__":
    raise SystemExit(main())
