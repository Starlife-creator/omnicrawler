"""Measure module boundaries in fresh processes; no flaky wall-clock thresholds."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _probe(code: str, cwd: Path, *args: str) -> dict:
    (cwd / "PORTABLE.flag").touch()
    result = subprocess.run(
        [sys.executable, "-c", code, *args], cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "OMNICRAWL_INSTALL_ROOT": str(cwd)},
        capture_output=True, text=True, encoding="utf8", timeout=100, check=True,
    )
    return json.loads(result.stdout.splitlines()[-1])


def test_registry_discovery_retains_real_factories_without_pipeline_core(tmp_path):
    payload = _probe("""
import sys, json
import omnicrawler.pipeline as pkg
from omnicrawler.pipeline import build_registry
from omnicrawler.pipeline.registry import build_registry as original
r = build_registry()
from omnicrawler.fetching.async_fetcher import HTTPXAsyncFetcher
from omnicrawler.fetching.browser_fetcher import BrowserFetcher
bare = 'omnicrawler.pipeline.core' not in sys.modules
from omnicrawler.pipeline import Pipeline, PipelineDependencies
from omnicrawler.pipeline import core
print(json.dumps({'same':build_registry is original and pkg.Pipeline is Pipeline is core.Pipeline
    and PipelineDependencies is core.PipelineDependencies, 'bare':bare,
    'known':set(pkg.__all__).issubset(dir(pkg)), 'factories':sorted(r.fetchers),
    'real':r.fetchers['browser'] is BrowserFetcher and r.fetchers['httpx_async'] is HTTPXAsyncFetcher}))
""", tmp_path)
    assert payload == {"same": True, "bare": True, "known": True, "factories":["browser","http","httpx_async"], "real":True}


def test_jsonl_only_cli_uses_real_atomic_export_without_unrelated_table_backends(tmp_path):
    (tmp_path / "a.html").write_text("<html><body><h1>Alpha 007</h1></body></html>", encoding="utf8")
    (tmp_path / "task.yaml").write_text(
        "project: {name: bounded, workspace: work}\nsource: {kind: file, local_files: [a.html]}\n"
        "outputs: {jsonl: true, csv: false, xlsx: false, parquet: false}\n", encoding="utf8",
    )
    diagnostic = _probe("""
import json, sys
from pathlib import Path
from omnicrawler.cli import main
try:
    main(['run', '--config', 'task.yaml', '--json'])
except SystemExit as exc:
    assert exc.code in (None, 0)
row, = [json.loads(line) for line in Path('work/output/records.jsonl').read_text(encoding='utf8').splitlines()]
print(json.dumps({'heading':row['data']['heading'], 'unused':sorted({'duckdb','openpyxl','pyarrow'} & sys.modules.keys()),
                  'atomic_output':'omnicrawler.services.atomic_output' in sys.modules}))
""", tmp_path)
    assert diagnostic == {"heading":"Alpha 007","unused":[],"atomic_output":True}


def test_only_empty_dependency_declaration_avoids_root_discovery(monkeypatch):
    from omnicrawler.plugins import plugin_dep_roots as roots

    calls = []
    monkeypatch.setattr(roots, "allowed_bases", lambda: calls.append("check") or ())
    assert roots.resolve_dependency_roots([]) == roots.DependencyRoots()
    assert calls == []
    assert not roots.resolve_dependency_roots(["fictional_benchmark_dependency"], finder=lambda _: None).ok
    assert calls == ["check"]


def test_configured_registry_still_admits_only_expected_signed_payload(tmp_path):
    import pytest

    from omnicrawler.pipeline import build_registry
    from tools.benchmarks.benchmark_local_startup import _signed_task

    cfg = _signed_task(tmp_path)
    registry = build_registry(cfg)
    assert "fixture" in registry.sources
    # Existing name collision policy remains unchanged; do not repoint the real browser factory.
    with pytest.raises(ValueError, match="重复"):
        registry.register_fetcher("browser", lambda: None)
    entry = tmp_path / "plugins_installed" / "fixture" / "plugin.py"
    entry.write_text(entry.read_text(encoding="utf8") + "# now different bytes\n", encoding="utf8")
    with pytest.raises(PermissionError, match="签名|验签"):
        build_registry(cfg)
