"""Re-run the existing synthetic detail and Chromium contracts; no outside sites or release build.

From the repository root: python -m tools.benchmarks.benchmark_audit_replay --output replay.json
Use --suite routes for the paired equal-request question. Never pool these scenarios.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import inspect
import json
import platform
import runpy
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from tools.benchmarks import benchmark_browser_local as browser

ROOT = Path(__file__).resolve().parents[2]
GRAPH = ROOT / "tests/fixtures/priority_detail_paths.json"
DETAIL_TEST = "tests/integration/test_priority_detail_paths.py"
CASE = DETAIL_TEST + "::test_three_runs_same_60_page_and_request_budgets"
ARMS = ("bfs", "legacy_fair", "detail_fair")


def snapshot():
    """Hash actual Python/config sources, not just HEAD (an existing checkout can be dirty)."""
    inputs = [GRAPH, ROOT / DETAIL_TEST, Path(__file__).resolve(), Path(browser.__file__)]
    inputs.extend(p for p in (ROOT / "src/omnicrawler").rglob("*") if p.suffix in {".py", ".yaml", ".yml", ".json"})
    fingerprint = hashlib.sha256()
    for p in sorted(inputs):
        fingerprint.update(p.relative_to(ROOT).as_posix().encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, check=True, capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        head = None
    return {"head": head, "sources_sha256": fingerprint.hexdigest()}


# T7 is an equal-request coverage exercise, not an elapsed-time benchmark.
# The oracle covers the whole eligible graph, not the subset a particular arm visited.
GOLD = {f"/books/{i}": f"SKU-{i:03d}" for i in range(1, 78)}
ROUTES = ("legacy_fair", "detail_fair")


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _inputs(fixture):
    graph = fixture["GRAPH"]
    _require(graph["list_1"] == {"utility_links": 52, "distinct_skus": [1, 7], "next": "/catalog/2"}
             and graph["list_2"] == {"utility_links": 0, "distinct_skus": [8, 77]}
             and graph["page_budget"] == graph["request_budget"] == 60
             and graph["detail_path"] == "/books" and graph["next_after"] == 4, "T7 problem changed")
    paths = ["/catalog/1", "/catalog/2", *(f"/guide/{i}" for i in range(52)), *GOLD]
    return {p: hashlib.sha256(fixture["_html"](p).encode()).hexdigest() for p in paths}


def _row_identity(row, origin, details):
    # Never stringify typed fields, or accept a correct value on another page.
    url = row.get("source_url")
    _require(isinstance(url, str) and url in details, "unexpected detail source")
    path = url.removeprefix(origin)
    sku = GOLD[path]
    _require(row.get("data") == {"sku": sku} and row.get("request_fingerprint") == details[url],
             "SKU, request and source disagree")
    proof = row.get("evidence")
    field = proof.get("sku") if isinstance(proof, dict) else None
    _require(isinstance(field, dict) and field.get("source_url") == url
             and field.get("raw_value") == field.get("clean_value") == sku
             and field.get("selector") == ".sku", "missing or mismatched field evidence")
    quality = proof.get("_quality")
    _require(isinstance(quality, dict) and quality.get("review_required") is False
             and quality.get("evidence_status") == {"sku": "supported"}, "unsupported field")
    return sku


def _documents(workspace, budget, origin, inputs):
    from omnicrawler.services.delivery_views import load_unique_json

    with contextlib.closing(sqlite3.connect((workspace / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        [(run, status, summary)] = db.execute("SELECT run_id, status, summary_json FROM runs")
        states = dict(db.execute("SELECT status, COUNT(*) FROM frontier GROUP BY status"))
        _require(status == "succeeded" and states.get("done") == budget and not states.get("in_progress")
                 and not db.execute("SELECT 1 FROM errors LIMIT 1").fetchone(), "Unqualified run/frontier totals")
        frontier = dict(db.execute("SELECT url,fingerprint FROM frontier WHERE status='done'"))
        _require(len(frontier) == budget and not db.execute(
            "SELECT 1 FROM frontier WHERE depth>2 OR url LIKE '%/out-of-scope' OR url LIKE '%/not-followed' LIMIT 1"
        ).fetchone(), "duplicate or out-of-scope frontier")
        visits = []
        details = {}
        for url, final, fingerprint, code, digest in db.execute(
            "SELECT url,final_url,request_fingerprint,status_code,content_sha256 FROM responses WHERE run_id=? ORDER BY id", (run,)
        ):
            path = url.removeprefix(origin)
            _require(url == final == origin + path and code == 200 and path in inputs and inputs[path] == digest
                     and frontier.get(url) == fingerprint, "response outside question or input digest mismatch")
            visits.append(path)
            if path in GOLD:
                details[url] = fingerprint
        _require(len(visits) == len(set(visits)) == budget, "response budget mismatch")
        stored = {}
        for rid, fingerprint, url, kind, data, evidence, created in db.execute(
            "SELECT record_id,request_fingerprint,source_url,record_type,data_json,evidence_json,created_at "
            "FROM records WHERE run_id=?", (run,)
        ):
            stored[rid] = {"record_id": rid, "run_id": run, "request_fingerprint": fingerprint, "source_url": url,
                           "record_type": kind, "created_at": created, "data": load_unique_json(data),
                           "evidence": load_unique_json(evidence)}
        [(receipt,)] = db.execute(
            "SELECT payload_json FROM stage_checkpoints WHERE stage='export_input' AND status='succeeded' "
            "AND run_id=? AND idempotency_key=?", (run, f"{run}:export:default"))
    return (states, visits, details, stored, load_unique_json(summary)["export"],
            load_unique_json(receipt)["output_receipts"])


def detail_result(directory, budget, *, inputs=None):
    """Read back the same question, independent of localized console output."""
    import yaml

    from omnicrawler.pipeline.export_receipts import export_receipts_match
    from omnicrawler.services.delivery_views import load_unique_json

    config = yaml.safe_load((directory / "task.yaml").read_text(encoding="utf-8"))
    [seed] = config["source"]["seeds"]
    origin = f"http://127.0.0.1:{urlsplit(seed).port}"
    _require(seed == origin + "/catalog/1" and budget == 60, "not the fixed loopback question")
    if inputs is None:
        inputs = _inputs(runpy.run_path(str(ROOT / DETAIL_TEST)))
    workspace = directory / "workspace"
    states, visits, details, stored, result, receipts = _documents(workspace, budget, origin, inputs)
    output = workspace / "output"
    emitted = []
    with (output / "records.jsonl").open(encoding="utf-8") as stream:
        for line in stream:
            row = load_unique_json(line)
            emitted.append(_row_identity(row, origin, details))
            _require(_digest(stored.pop(row["record_id"], None)) == _digest(row), "SQLite and JSONL disagree")
    _require(not stored and len(emitted) == len(set(emitted)) == len(details), "duplicate or omitted visited SKU")
    _require({"records.jsonl", "records.csv"} <= receipts.keys()
             and export_receipts_match(workspace, result, receipts), "delivery receipt mismatch")
    emitted.sort()
    return {"done_pages": len(visits), "pending_at_budget": states.get("pending", 0),
            "visited_second_list": "/catalog/2" in visits, "distinct_skus": len(emitted),
            "sku_sha256": hashlib.sha256(json.dumps(emitted, separators=(",", ":")).encode()).hexdigest(),
            "sku_denominator": len(GOLD), "unvisited_skus": len(GOLD) - len(emitted),
            "ordered_visits": visits, "delivery_sha256": receipts["records.jsonl"]["sha256"]}


def _route_config(config, origin, arm):
    raw = copy.deepcopy(config.raw)
    crawl = raw["crawl"]
    hints = crawl.pop("priority_detail_paths")
    _require(arm in ROUTES and hints == (["/books"] if arm == "detail_fair" else [])
             and crawl["strategy"] == "priority" and crawl["priority_pagination"]["after"] == 4
             and crawl["max_requests"] == crawl["max_pages"] == 60 and crawl["concurrency"] == 1
             and raw["source"]["seeds"] == [origin + "/catalog/1"]
             and raw["egress"]["allowed_domains"] == ["127.0.0.1"]
             and raw["egress"]["allowed_ports"] == [urlsplit(origin).port]
             and raw["http"]["respect_robots"] is True, "route config outside contract")
    # Only the declared hint may vary. Canonicalize generated fixture locations, not method behavior.
    raw["project"]["workspace"] = "<fresh>"
    raw["source"]["seeds"] = ["<loopback>/catalog/1"]
    raw["egress"]["allowed_ports"] = ["<fixture-port>"]
    return _digest(raw)


def _check_observations(origin, visits, fetched, extracted, trace):
    _require(len(visits) == 61 and visits == ["/robots.txt", *trace], "request budget or server trace mismatch")
    _require(fetched == [("http", origin + p) for p in trace], "actual fetcher mismatch")
    _require(extracted == [("html", origin + p, int(p in GOLD)) for p in trace], "actual processor mismatch")


def _route_arm(fixture, directory, origin, visits, arm, inputs):
    from omnicrawler.extraction.extractors import HTMLProcessor
    from omnicrawler.fetching.http_client import HTTPFetcher
    from omnicrawler.pipeline import Pipeline

    opts = {"strategy": "priority", "priority_pagination": {"after": 4}}
    if arm == "detail_fair":
        opts["priority_detail_paths"] = ["/books"]
    cfg = fixture["_task"](directory, origin, opts)
    common = _route_config(cfg, origin, arm)
    visits.clear()
    fetched, extracted = [], []
    with Pipeline(cfg) as pipeline:
        _require(pipeline.registry.fetchers["http"] is HTTPFetcher and pipeline.registry.processors["html"] is HTMLProcessor,
                 "provider not bound to built-in factories")
        pipeline.registry.register_hook("after_fetch", lambda **kw: fetched.append((kw["engine"], kw["result"].final_url)))
        pipeline.registry.register_hook("after_extract", lambda **kw: extracted.append(
            (kw["processor"], kw["result"].final_url, kw["count"])))
        _require(not pipeline.robots.allowed(origin + "/books/robots-denied") and visits == ["/robots.txt"],
                 "robots preflight mismatch")
        result = pipeline.run(run_pdf=False)
        _require(result["status"] == "succeeded" and result["processed"] == 60, "unfinished route")
    sample = detail_result(directory, 60, inputs=inputs)
    _check_observations(origin, visits, fetched, extracted, sample["ordered_visits"])
    return {**sample, "common_config_sha256": common, "requests": len(visits) - 1,
            "actual_provider": ["builtin.HTTPFetcher", "builtin.HTMLProcessor"]}


def same_question(repetitions, directory):
    """Run only the two priority routes against the same loopback server and independent workspaces."""
    fixture = runpy.run_path(str(ROOT / DETAIL_TEST))
    inputs = _inputs(fixture)
    problem = {"id": "t7-local-coverage-v1", "gold_sha256": _digest(GOLD), "sku_denominator": len(GOLD),
               "input_surface_sha256": _digest(inputs), "fixture_sha256": hashlib.sha256(GRAPH.read_bytes()).hexdigest(),
               "page_budget": 60, "request_budget": 60, "robots_preflight_per_arm_outside_budget": 1,
               "machine_scope": "single_host_same_process", "concurrency": 1, "workload": "synthetic_loopback"}
    samples = []
    common = None
    serve = contextlib.contextmanager(inspect.unwrap(fixture["catalogue"]))
    with serve() as (origin, visits):
        _require(origin == f"http://127.0.0.1:{urlsplit(origin).port}", "loopback fixture required")
        for rep in range(1, repetitions + 1):
            for arm in (ROUTES if rep % 2 else reversed(ROUTES)):
                row = {"arm": arm, "repetition": rep, "status": "failed"}
                samples.append(row)
                try:
                    evidence = _route_arm(fixture, directory / f"{rep}-{arm}", origin, visits, arm, inputs)
                    if common is None:
                        common = evidence["common_config_sha256"]
                    _require(common == evidence["common_config_sha256"], "shared configuration changed")
                    row.update(evidence, status="qualified")
                except (OSError, LookupError, RuntimeError, TypeError, ValueError, sqlite3.Error, AssertionError) as exc:
                    row["reason"] = type(exc).__name__
    problem["common_config_sha256"] = common
    qualified = sum(row["status"] == "qualified" for row in samples)
    return {"status": "qualified" if qualified == 2 * repetitions and repetitions else "not_qualified",
            "question": problem, "question_sha256": _digest(problem), "samples": samples,
            "attempts": len(samples), "qualified_attempts": qualified,
            "performance_ranking": None,
            "limitations": ["no_job_cpu_or_memory_budget", "no_cold_warm_split", "no_noise_estimate"]}


def routes(repetitions):
    with tempfile.TemporaryDirectory(prefix="omni-route-pair-") as directory:
        return same_question(repetitions, Path(directory).resolve())


def detail(repetitions):
    graph = json.loads(GRAPH.read_text("utf-8"))
    result = {"status": "running", "page_budget": graph["page_budget"], "request_budget": graph["request_budget"],
              "fixture_sha256": hashlib.sha256(GRAPH.read_bytes()).hexdigest(),
              "robots_preflight_per_arm_outside_budget": 1, "samples": []}
    with tempfile.TemporaryDirectory(prefix="omni-detail-replay-") as path:
        for n in range(1, repetitions + 1):
            slot = Path(path).resolve() / str(n)
            slot.mkdir()
            # Reuse the existing fixture and its actual HTTP counters, robots assertion,
            # scope controls and release-independent golden business result; do not clone the graph.
            run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                  "--basetemp", str(slot / "pytest"), CASE], cwd=ROOT,
                                 env=browser._env(slot / "profile"), capture_output=True, timeout=180)
            if run.returncode:
                result.update(status="failed", failed_repetition=n, reason=f"pytest exit {run.returncode}: {CASE}")
                return result
            for arm in ARMS:
                matches = {p.parent.resolve() for p in (slot / "pytest").rglob("task.yaml") if p.parent.name == arm}
                if len(matches) != 1:
                    raise ValueError(f"Expected one persisted synthetic detail run for {arm}")
                sample = detail_result(matches.pop(), graph["page_budget"])
                if any(old["arm"] == arm and old["sku_sha256"] != sample["sku_sha256"] for old in result["samples"]):
                    raise ValueError(f"Non-reproducible business output for {arm}")
                result["samples"].append({"arm": arm, "repetition": n, **sample})
    result["status"] = "qualified"
    return result


def main():
    sys.path.insert(0, str(ROOT / "src"))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["all", "detail", "browser", "routes"], default="all")
    parser.add_argument("--repetitions", type=int, choices=range(1, 10), default=3, metavar="1-9")
    parser.add_argument("--output", type=Path, help="write a new JSON receipt without overwriting another run")
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error("output already exists")
    before = snapshot()
    report = {"protocol": 1, "platform": platform.system(), "python": platform.python_version(),
              "source_before": before, "requested_repetitions": args.repetitions, "scenarios": {}}
    for name, fn in (("routes", lambda: routes(args.repetitions)),
                     ("detail", lambda: detail(args.repetitions)),
                     ("browser", lambda: browser.benchmark((10, 100), args.repetitions))):
        if args.suite not in ("all", name):
            continue
        try:
            result = fn()
        except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
            result = {"status": "failed", "reason": type(exc).__name__}
        report["scenarios"][name] = result
    after = snapshot()
    report["source_after"] = after
    report["status"] = ("source_changed" if before["sources_sha256"] != after["sources_sha256"]
                        else "qualified" if all(s["status"] == "qualified" for s in report["scenarios"].values())
                        else "not_qualified")
    raw = json.dumps(report, indent=2, ensure_ascii=False)
    if args.output:
        with args.output.open("x", encoding="utf-8") as out:
            out.write(raw + "\n")
    print(raw)
    return 0 if report["status"] == "qualified" else 2


if __name__ == "__main__":
    raise SystemExit(main())
