"""Re-run the existing synthetic detail and Chromium contracts; no outside sites or release build.

From the repository root: python -m tools.benchmarks.benchmark_audit_replay --output replay.json
The two scenarios measure different things; do not pool their results.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import platform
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


def detail_result(directory, budget):
    """Read persisted results independently of localized console output."""
    workspace = directory / "workspace"
    with contextlib.closing(sqlite3.connect((workspace / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        states = dict(db.execute("SELECT status, COUNT(*) FROM frontier GROUP BY status"))
        [(status,)] = db.execute("SELECT status FROM runs")
        if status != "succeeded" or states.get("done") != budget or states.get("in_progress", 0):
            raise ValueError("Unqualified run/frontier totals")
        visited = {urlsplit(url).path for (url,) in db.execute("SELECT url FROM frontier WHERE status='done'")}
        stored = [json.loads(raw)["sku"] for (raw,) in db.execute("SELECT data_json FROM records")]
    emitted = sorted(json.loads(line)["data"]["sku"] for line in
                     (workspace / "output/records.jsonl").read_text("utf-8").splitlines())
    expected = {f"SKU-{int(path.rsplit('/', 1)[1]):03d}" for path in visited if path.startswith("/books/")}
    if len(visited) != budget or sorted(stored) != emitted or len(emitted) != len(expected) or set(emitted) != expected:
        raise ValueError("Visited details, persisted rows, and exported SKUs disagree")
    return {"done_pages": len(visited), "pending_at_budget": states.get("pending", 0),
            "visited_second_list": "/catalog/2" in visited, "distinct_skus": len(expected),
            "sku_sha256": hashlib.sha256(json.dumps(emitted, separators=(",", ":")).encode()).hexdigest()}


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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["all", "detail", "browser"], default="all")
    parser.add_argument("--repetitions", type=int, choices=range(1, 10), default=3, metavar="1-9")
    parser.add_argument("--output", type=Path, help="write a new JSON receipt without overwriting another run")
    args = parser.parse_args()
    if args.output and args.output.exists():
        parser.error("output already exists")
    before = snapshot()
    report = {"protocol": 1, "platform": platform.system(), "python": platform.python_version(),
              "source_before": before, "requested_repetitions": args.repetitions, "scenarios": {}}
    for name, fn in (("detail", lambda: detail(args.repetitions)),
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
