"""Compare two SOURCE trees on identical offline fixtures; never uses production input.

  python tools/benchmarks/benchmark_local_startup.py --baseline ../old --candidate . \
      --repetitions 7 --output benchmark.json

Fresh Python process is NOT an OS-cold cache, frozen-app cold start or browser launch.
Warmed trials reuse an interpreter, never a database, registry or result set.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import platform
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HTML = "<html><body><article><h1>Alpha 007</h1></article></body></html>\n"
CONFIG = (
    "project: {name: bounded, workspace: work}\n"
    "source: {kind: file, local_files: [a.html]}\n"
    "outputs: {jsonl: true, csv: false, xlsx: false, parquet: false}\n"
)
REGISTRY_BATCH = 200
REGISTRY = ("from omnicrawler.pipeline import build_registry; "
            "assert sorted(build_registry().fetchers)==['browser','http','httpx_async']")


def _project(root: Path) -> Path:
    root.mkdir()
    (root / "a.html").write_text(HTML, encoding="utf8")
    path = root / "task.yaml"
    path.write_text(CONFIG, encoding="utf8")
    return path


def _qualified(config: Path) -> None:
    path = config.parent / "work" / "output" / "records.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
    if len(rows) != 1 or rows[0]["data"]["heading"] != "Alpha 007":
        raise RuntimeError("incorrect local JSONL output")


def _run_child(args: list[str], cwd: Path, env: dict[str, str]) -> tuple[float, str]:
    start = time.perf_counter()
    result = subprocess.run([sys.executable, *args], env=env, cwd=cwd, capture_output=True,
                            text=True, encoding="utf8", timeout=90)
    if result.returncode:
        raise RuntimeError(f"benchmark subprocess exited {result.returncode}: {result.stderr[-1500:]} {result.stdout[-900:]}")
    return round((time.perf_counter() - start) * 1000, 3), result.stdout


def _signed_task(root: Path):
    """Build a disposable *signed* minimal plugin; private keys live in RAM only."""
    from datetime import UTC, datetime

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from omnicrawler.core.config import DEFAULTS, AppConfig, deep_merge
    from omnicrawler.plugins.identity import UserIdentity
    from omnicrawler.plugins.package_manifest import (
        MAINTAINER_SIGNATURE_NAME,
        MANIFEST_NAME,
        sign_creator_package,
    )
    from omnicrawler.plugins.signing import generate_keypair, sign_bytes

    pkg = root / "plugins_installed" / "fixture"
    pkg.mkdir(parents=True)
    entry = pkg / "plugin.py"
    entry.write_text('PLUGIN_METADATA={"name":"fixture","version":"1.0.0","plugin_types":["source"]}\n'
                     'def handle(operation, payload): return {}\n', encoding="utf8")
    (pkg / "plugin.yaml").write_text('compatible_core: ">=1.0.0"\n', encoding="utf8")
    author = UserIdentity("fixture", Ed25519PrivateKey.generate(), datetime.now(UTC))
    sign_creator_package(pkg, package_type="plugin", package_id="fixture", version="1.0.0",
                         identity=author, legacy_target="plugin.py")
    private, public = generate_keypair()
    (pkg / MAINTAINER_SIGNATURE_NAME).write_bytes(sign_bytes((pkg / MANIFEST_NAME).read_bytes(), private))
    (pkg / "plugin.py.sig").write_bytes(sign_bytes(entry.read_bytes(), private))
    return AppConfig(root / "fixture.yaml", root, deep_merge(dict(DEFAULTS), {
        "plugins": {"paths": ["plugins_installed"], "enabled_market_plugins": ["fixture"],
                    "trust_public_key": public.decode(), "signature_policy": "strict", "fail_open": False},
    }), root / "work")


def _warm(root: Path, count: int) -> dict[str, list[float]]:
    from omnicrawler.cli import main as cli
    from omnicrawler.pipeline import build_registry
    from omnicrawler.plugins.plugin_dep_roots import resolve_dependency_roots

    signed_config = _signed_task(root / "signed")
    result: dict[str, list[float]] = {key: [] for key in ("registry_warm", "cli_run_warm", "signed_registry_warm", "empty_deps_warm")}
    for i in range(count + 1):
        cfg = _project(root / str(i))
        start = time.perf_counter()
        for _ in range(REGISTRY_BATCH):
            registry = build_registry()
        elapsed = (time.perf_counter() - start) * 1000 / REGISTRY_BATCH
        if sorted(registry.fetchers) != ["browser", "http", "httpx_async"]:
            raise RuntimeError("native registry changed")
        if i:
            result["registry_warm"].append(round(elapsed, 3))
        start = time.perf_counter()
        for _ in range(REGISTRY_BATCH):
            empty = resolve_dependency_roots(())
        elapsed = (time.perf_counter() - start) * 1000 / REGISTRY_BATCH
        if not empty.ok or empty.roots:
            raise RuntimeError("empty declaration unexpectedly granted roots")
        if i:
            result["empty_deps_warm"].append(round(elapsed, 6))
        start = time.perf_counter()
        signed = build_registry(signed_config)
        elapsed = (time.perf_counter() - start) * 1000
        if "fixture" not in signed.sources:
            raise RuntimeError("strict signed fixture was not admitted")
        if i:
            result["signed_registry_warm"].append(round(elapsed, 3))
        start = time.perf_counter()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            try:
                cli(["run", "--config", str(cfg), "--json"])
            except SystemExit as error:
                if error.code not in (None, 0):
                    raise
        elapsed = (time.perf_counter() - start) * 1000
        if not json.loads(output.getvalue())["ok"]:
            raise RuntimeError("CLI did not complete")
        _qualified(cfg)
        if i:
            result["cli_run_warm"].append(round(elapsed, 3))
    return result


def compare(baseline: Path, candidate: Path, repetitions: int) -> dict:
    if not 3 <= repetitions <= 100:
        raise ValueError("--repetitions must be 3..100")
    trees = {"baseline": baseline.resolve(), "candidate": candidate.resolve()}
    results: dict[str, dict[str, list[float]]] = {
        n: {"registry_fresh": [], "cli_run_fresh": []} for n in trees
    }
    for tree in trees.values():
        if not (tree / "src" / "omnicrawler" / "_version.py").is_file():
            raise ValueError("expected two OmniCrawler source trees")
    with tempfile.TemporaryDirectory(prefix="omnicrawler-local-startup-") as name:
        root = Path(name)
        envs = {}
        for label, tree in trees.items():
            base = root / label
            base.mkdir()
            (base / "PORTABLE.flag").touch()
            # Use isolated fresh bytecode caches for BOTH trees, seed via the same warm-up.
            # Code must reside on the same filesystem and have identical
            # discovery markers: comparing a /tmp archive with an ext4 checkout
            # directly would confound the result. Do not copy installed runtimes.
            staged = root / f"source-{label}"
            staged.mkdir()
            for name in ("src", "configs"):
                shutil.copytree(tree / name, staged / name, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            shutil.copyfile(tree / "pyproject.toml", staged / "pyproject.toml")
            envs[label] = {**os.environ, "PYTHONPATH": str(staged / "src"),
                           "OMNICRAWL_INSTALL_ROOT": str(base), "HOME": str(base),
                           "LOCALAPPDATA": str(base), "XDG_CACHE_HOME": str(base / "cache"),
                           "PYTHONPYCACHEPREFIX": str(base / "pycache"), "PYTHONHASHSEED": "0"}
            envs[label].pop("PYTHONDONTWRITEBYTECODE", None)
        for i in range(repetitions + 1):
            for label in (list(trees) if i % 2 == 0 else list(reversed(trees))):
                base = root / label
                cfg = _project(base / f"fresh-{i}")
                reg_ms, _ = _run_child(["-c", REGISTRY], base, envs[label])
                run_ms, output = _run_child(["-m", "omnicrawler", "run", "--config", str(cfg), "--json"],
                                             base, envs[label])
                if not json.loads(output)["ok"]:
                    raise RuntimeError("CLI did not complete")
                _qualified(cfg)
                if i:
                    results[label]["registry_fresh"].append(reg_ms)
                    results[label]["cli_run_fresh"].append(run_ms)
        # Bound time-order bias on a shared host: alternate short warmed blocks
        # rather than running ALL baseline timings before ALL candidate timings.
        for block, offset in enumerate(range(0, repetitions, 3)):
            for label in (list(trees) if block % 2 == 0 else list(reversed(trees))):
                warm = root / label / f"warm-{block}"
                warm.mkdir()
                _, raw = _run_child([str(Path(__file__).resolve()), "--warm-worker", str(warm),
                                     str(min(3, repetitions - offset))], warm, envs[label])
                for key, values in json.loads(raw).items():
                    results[label].setdefault(key, []).extend(values)
    return {
        "profile": "local HTML to JSONL (no plugins); separate strict registry with one signed zero-dependency fixture; no network input",
        "comparison": "alternating matched fresh processes (interpreter and code cold, OS cache not controlled); "
                      "alternating warm blocks of up to 3 per interpreter (each with 1 discarded warm-up); fresh workspaces",
        "metric": "wall milliseconds through successful command exit, outputs read and asserted for every trial",
        "non_claims": ["first-record latency", "frozen startup", "browser throughput", "external product ranking"],
        "python": platform.python_version(), "platform": platform.platform(), "repetitions": repetitions,
        "registry_warm_batch_size": REGISTRY_BATCH,
        "source_sha256": {
            label: {path: hashlib.sha256((tree / path).read_bytes()).hexdigest()
                    for path in ("src/omnicrawler/pipeline/__init__.py", "src/omnicrawler/pipeline/exporters.py",
                                 "src/omnicrawler/plugins/plugin_dep_roots.py")}
            for label, tree in trees.items()
        },
        "input_sha256": hashlib.sha256(HTML.encode()).hexdigest(),
        "config_sha256": hashlib.sha256(CONFIG.encode()).hexdigest(),
        "raw_ms": results, "median_ms": {
            label: {k: round(statistics.median(v), 6) for k, v in data.items()} for label, data in results.items()
        },
    }


def main() -> None:
    if len(sys.argv) == 4 and sys.argv[1] == "--warm-worker":
        print(json.dumps(_warm(Path(sys.argv[2]), int(sys.argv[3]))))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repetitions", type=int, default=7)
    args = parser.parse_args()
    report = compare(args.baseline, args.candidate, args.repetitions)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf8")
    print(json.dumps(report["median_ms"], sort_keys=True))


if __name__ == "__main__":
    main()
