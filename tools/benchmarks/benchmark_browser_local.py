"""Measure a fresh CLI and the same CLI in a warmed interpreter on equal browser work.

    python tools/benchmarks/benchmark_browser_local.py --sizes 10 100 --repetitions 3

Only fixed, synthetic loopback HTML is served. Nothing is downloaded. The normal
host Playwright configuration and crawler run are used. Each measured invocation
gets a fresh task, DB and browser. A warmed interpreter is NOT a warmed browser,
a persistent service, a frozen-app measurement or an operating-system cold boot.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.metadata
import io
import json
import os
import platform
import re
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

SOURCE = Path(__file__).resolve().parents[2]
ARMS = ("fresh_cli", "warm_python_cli")
BROWSER = "playwright-chromium"


def truth(size):
    return [{"id": f"ROW-{i:03}", "body": f"Synthetic note {i:03}.", "rendered": "DOM ready"}
            for i in range(1, size + 1)]


def digest(rows):
    data = json.dumps(sorted(rows, key=lambda row: row["id"]), ensure_ascii=True,
                      separators=(",", ":"), sort_keys=True).encode()
    return hashlib.sha256(data).hexdigest()


def page(number):
    return (f'<!doctype html><meta charset=utf-8><main><h1 id="item">ROW-{number:03}</h1>'
            f'<p id="body">Synthetic note {number:03}.</p><span id="rendered">not rendered</span></main>'
            '<script>document.getElementById("rendered").textContent="DOM ready"</script>').encode()


@contextlib.contextmanager
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            route = urlsplit(self.path).path
            match = re.fullmatch(r"/(page|warm)/([0-9]{3})", route)
            if match and 1 <= int(match.group(2)) <= 100:
                with self.server.lock:
                    self.server.hits[route] += 1
                status, typ, body = 200, "text/html; charset=utf-8", page(int(match.group(2)))
            elif route == "/robots.txt":
                status, typ, body = 200, "text/plain", b"User-agent: *\nAllow: /\n"
            else:
                status, typ, body = 404, "text/plain", b"not part of the fixture"
            self.send_response(status)
            self.send_header("Content-Type", typ)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.hits = Counter()
    server.lock = threading.Lock()
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        worker.join()


def config(directory, port, size, *, warming=False):
    directory.mkdir()
    segment = "warm" if warming else "page"
    urls = [f"http://127.0.0.1:{port}/{segment}/{i:03}" for i in range(1, size + 1)]
    raw = {
        "project": {"name": "loopback-browser", "workspace": "work"},
        "source": {"kind": "browser", "seeds": urls},
        "crawl": {"allow_domains": ["127.0.0.1"], "max_pages": size, "max_depth": 0, "concurrency": 1},
        "http": {"allow_private_network": True, "respect_robots": True, "delay_seconds": 0, "retries": 0},
        "browser": {"engine": "playwright", "headless": True, "pool_size": 1, "wait_until": "domcontentloaded"},
        "extract": {"mode": "html", "fields": {
            key: {"selector": selector, "type": "text", "required": True}
            for key, selector in (("id", "#item"), ("body", "#body"), ("rendered", "#rendered"))}},
        "outputs": {"jsonl": True, "csv": False, "xlsx": False, "parquet": False},
    }
    target = directory / "task.yaml"
    target.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    return target


def _records(path, size):
    rows = [json.loads(line)["data"] for line in path.read_text(encoding="utf-8-sig").splitlines()]
    expected = truth(size)
    if len(rows) != size or any(set(row) != set(expected[0]) for row in rows) or digest(rows) != digest(expected):
        raise ValueError(f"Incorrect delivered JSONL for {size} pages ({len(rows)} rows); timing not qualified")
    return digest(rows)


def _qualify(cfg, size, envelope):
    # Some public CLI versions place human-readable text in envelope.output.
    # The run DB is the durable authority; do not parse translated console text.
    if envelope.get("ok") is not True:
        raise ValueError("Unsuccessful CLI; timing not qualified")
    path = cfg.parent / "work/state.sqlite3"
    if not path.is_file():
        raise ValueError("CLI did not create its run database")
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        runs = list(conn.execute("select run_id, status from runs"))
        if len(runs) != 1 or runs[0][1] != "succeeded":
            raise ValueError("Expected one successful fresh run")
        run_id = runs[0][0]
        n_rows = conn.execute("select count(*) from records where run_id=?", (run_id,)).fetchone()[0]
        n_errors = conn.execute("select count(*) from errors where run_id=?", (run_id,)).fetchone()[0]
        if n_rows != size or n_errors:
            raise ValueError(f"Expected {size} stored business records; got {n_rows} with {n_errors} errors")
    return _records(cfg.parent / "work/output/records.jsonl", size)


def _env(profile):
    profile.mkdir()
    (profile / "PORTABLE.flag").touch()
    env = os.environ.copy()
    browser_cache = env.get("PLAYWRIGHT_BROWSERS_PATH")
    if not browser_cache:
        if os.name == "nt" and env.get("LOCALAPPDATA"):
            browser_cache = str(Path(env["LOCALAPPDATA"]) / "ms-playwright")
        elif sys.platform == "darwin":
            browser_cache = str(Path.home() / "Library/Caches/ms-playwright")
        else:
            browser_cache = str(Path(env.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "ms-playwright")
    env.update(PYTHONPATH=str(SOURCE / "src"), PYTHONHASHSEED="0", PYTHONUTF8="1",
               PYTHONDONTWRITEBYTECODE="1", PLAYWRIGHT_BROWSERS_PATH=browser_cache,
               OMNICRAWL_INSTALL_ROOT=str(profile), HOME=str(profile), USERPROFILE=str(profile),
               LOCALAPPDATA=str(profile), APPDATA=str(profile), XDG_CACHE_HOME=str(profile),
               NO_PROXY="localhost,127.0.0.1", no_proxy="localhost,127.0.0.1")
    for key in list(env):
        if key.lower() in {"http_proxy", "https_proxy", "all_proxy"}:
            del env[key]
    return env


def _cli_in_process(cfg):
    from omnicrawler.cli import main
    stdout = io.StringIO()
    start = time.perf_counter()
    with contextlib.redirect_stdout(stdout):
        try:
            main(["run", "--config", str(cfg), "--json"])
        except SystemExit as exc:
            if exc.code not in (0, None):
                raise RuntimeError(f"CLI exited {exc.code}") from exc
    elapsed = time.perf_counter() - start
    return elapsed, json.loads(stdout.getvalue())


def _warm_child(prime, measured):
    _, pre = _cli_in_process(prime)
    _qualify(prime, 1, pre)
    elapsed, envelope = _cli_in_process(measured)
    print(json.dumps({"seconds": elapsed, "envelope": envelope}, ensure_ascii=True))


def _browser_info():
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError:
        return {"status": "environment_blocked", "reason": "Playwright Python package unavailable"}
    try:
        with sync_playwright() as lib:
            browser = lib.chromium.launch(channel="chromium", headless=True)
            try:
                return {"status": "ready", "chromium": browser.version,
                        "playwright": importlib.metadata.version("playwright")}
            finally:
                browser.close()
    except (Error, OSError) as exc:
        # Bound/sanitize the visible diagnostic; do not include local executable or profile paths.
        text = str(exc)
        reason = ("Chromium executable missing" if "executable doesn't exist" in text.casefold()
                  else "Chromium preflight could not launch: " + type(exc).__name__)
        return {"status": "environment_blocked", "reason": reason}


def _sub(args, env, cwd, *, timeout):
    started = time.perf_counter()
    run = subprocess.run([sys.executable, *args], env=env, cwd=cwd, capture_output=True,
                         encoding="utf-8", errors="replace", timeout=timeout)
    elapsed = time.perf_counter() - started
    if run.returncode:
        # The fixture is synthetic. Suppress installation paths in the published report.
        try:
            tail = json.loads(run.stdout).get("error", {}).get("message") or run.stderr[-400:]
        except (ValueError, AttributeError):
            tail = (run.stderr or run.stdout)[-400:]
        raise RuntimeError(f"Child exited {run.returncode}: {tail}")
    return elapsed, json.loads(run.stdout)


def _db_error(cfg):
    path = cfg.parent / "work/state.sqlite3"
    if not path.is_file():
        return ""
    try:
        with contextlib.closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            cols = {r[1] for r in conn.execute("pragma table_info(errors)")}
            wanted = [k for k in ("error_type", "error_message", "message") if k in cols]
            if wanted:
                row = conn.execute("select " + ",".join(wanted) + " from errors limit 1").fetchone()
                return ": ".join(str(value) for value in (row or ()))[:350]
    except sqlite3.Error:
        pass
    return ""


def benchmark(sizes=(10, 100), repetitions=3, *, timeout=200):
    sizes = tuple(sizes)
    if not sizes or len(set(sizes)) != len(sizes) or any(not 1 <= n <= 100 for n in sizes):
        raise ValueError("sizes must be distinct integers in 1..100")
    if not 1 <= repetitions <= 12:
        raise ValueError("repetitions must be 1..12")
    report = {"protocol": "local-browser-equal-pages-v1", "status": "running",
              "python": platform.python_version(), "os": f"{platform.system()} {platform.release()}",
              "sizes": list(sizes), "repetitions": repetitions,
              "scope": "new CLI process vs same CLI on a primed interpreter; browser/task/DB fresh per run",
              "engine": BROWSER, "wait_until": "domcontentloaded", "workers": 1,
              "selection": "fixed unique seeds, no external links, no stored results or browser reused between runs",
              "fixture": "identical loopback bytes; scripts set the DOM marker; business JSONL verified after timing",
              "samples": []}
    with tempfile.TemporaryDirectory(prefix="oc-browser-bench-") as temp:
        root = Path(temp)
        _, info = _sub([str(Path(__file__).resolve()), "--_probe"], _env(root / "runtime-probe"), root, timeout=40)
        report["runtime"] = info
        if info["status"] != "ready":
            report["status"] = "environment_blocked"
            return report
        with site() as server:
            for count in sizes:
                for rep in range(repetitions):
                    for arm in (ARMS if rep % 2 == 0 else reversed(ARMS)):
                        slot = root / f"{count}-{rep}-{arm}"
                        slot.mkdir()
                        env = _env(slot / "profile")
                        cfg = config(slot / "measurement", server.server_port, count)
                        prime = config(slot / "warmup", server.server_port, 1, warming=True)
                        before = server.hits.copy()
                        try:
                            if arm == "fresh_cli":
                                seconds, envelope = _sub(["-m", "omnicrawler", "run", "--config", str(cfg), "--json"],
                                                         env, slot, timeout=timeout)
                            else:
                                _, warm = _sub([str(Path(__file__).resolve()), "--_warm", str(prime), str(cfg)],
                                               env, slot, timeout=timeout)
                                seconds, envelope = warm["seconds"], warm["envelope"]
                            output_hash = _qualify(cfg, count, envelope)
                            hits = {k: v for k, v in (server.hits-before).items() if k.startswith("/page/")}
                            expected = {f"/page/{i:03}": 1 for i in range(1, count + 1)}
                            if hits != expected:
                                raise ValueError("Fixture server did not receive exactly one document request per seed")
                        except (RuntimeError, ValueError, OSError, subprocess.SubprocessError) as exc:
                            detail = _db_error(cfg) or str(exc)
                            # Publish only the short synthetic reason, not filesystem/profile paths.
                            detail = detail.replace(str(root), "<temporary>").replace(str(SOURCE), "<source>")
                            detail = detail.replace(str(Path.home()), "<home>")
                            report.update(status="failed", failed_arm=arm, failed_size=count, reason=detail[:450])
                            return report
                        report["samples"].append({"size": count, "repetition": rep + 1, "arm": arm,
                                                  "seconds": round(seconds, 6), "document_requests": sum(hits.values()),
                                                  "valid_records": count, "business_sha256": output_hash})
    report["median_seconds"] = {str(size): {arm: round(statistics.median(
        sample["seconds"] for sample in report["samples"] if sample["size"] == size and sample["arm"] == arm
    ), 6) for arm in ARMS} for size in sizes}
    report["status"] = "qualified"
    return report


def main():
    if sys.argv[1:] == ["--_probe"]:
        print(json.dumps(_browser_info()))
        return 0
    if len(sys.argv) == 4 and sys.argv[1] == "--_warm":
        _warm_child(Path(sys.argv[2]), Path(sys.argv[3]))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sizes", type=int, nargs="+", default=[10, 100])
    parser.add_argument("--repetitions", type=int, default=3)
    parser.add_argument("--output", type=Path, help="new JSON file; existing files are never replaced")
    options = parser.parse_args()
    result = benchmark(options.sizes, options.repetitions)
    raw = json.dumps(result, indent=2, ensure_ascii=False)
    if options.output:
        with options.output.open("x", encoding="utf-8") as stream:
            stream.write(raw + "\n")
    print(raw)
    return 0 if result["status"] == "qualified" else 2


if __name__ == "__main__":
    raise SystemExit(main())
