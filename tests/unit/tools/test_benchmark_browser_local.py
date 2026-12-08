"""Contract checks for the loopback-only browser CLI protocol; no mocked timings."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import urllib.request

import pytest

from tools.benchmarks import benchmark_browser_local as bench


def test_measured_arms_get_identical_sources_and_new_workspaces(tmp_path):
    one = bench.config(tmp_path / "cold", 12345, 10)
    two = bench.config(tmp_path / "warm", 12345, 10)
    cfg = json.loads(one.read_text(encoding="utf8"))
    assert one.read_bytes() == two.read_bytes() and one.parent != two.parent
    assert cfg["source"]["kind"] == "browser" and cfg["crawl"]["max_depth"] == 0
    assert len(set(cfg["source"]["seeds"])) == cfg["crawl"]["max_pages"] == 10
    assert cfg["browser"]["pool_size"] == cfg["crawl"]["concurrency"] == 1
    assert cfg["http"]["respect_robots"] and cfg["crawl"]["allow_domains"] == ["127.0.0.1"]
    assert not any("storage_state" in s for s in cfg["browser"])


def test_site_has_offline_dynamic_marker_and_exact_business_request_count():
    with bench.site() as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(origin + "/robots.txt", timeout=3) as stream:
            assert b"Allow: /" in stream.read()
        with opener.open(origin + "/page/001", timeout=3) as stream:
            html = stream.read()
            assert b"not rendered</span>" in html and b".textContent=" in html
        assert server.hits == {"/page/001": 1}


def test_qualify_rejects_missing_duplicate_and_unrendered_values(tmp_path):
    root = tmp_path / "work/output"
    root.mkdir(parents=True)
    file = root / "records.jsonl"
    env = {"ok": True, "output": "localized console output"}
    db = tmp_path / "work/state.sqlite3"
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.executescript("create table runs(run_id, status); insert into runs values('a','succeeded');"
                           "create table errors(run_id); create table records(run_id);"
                           "insert into records values ('a'),('a')")

    def write(rows):
        file.write_text("\n".join(json.dumps({"data": row, "unstable_receipt": i}) for i, row in enumerate(rows)),
                        encoding="utf8")

    rows = bench.truth(2)
    write(list(reversed(rows)))
    assert bench._qualify(tmp_path / "task.yaml", 2, env) == bench.digest(rows)
    for wrong in ([rows[0]], [rows[0], rows[0]], [rows[0], {**rows[1], "rendered": "not rendered"}]):
        write(wrong)
        with pytest.raises(ValueError):
            bench._qualify(tmp_path / "task.yaml", 2, env)
    write(rows)
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("insert into errors values('a')")
        conn.commit()
    with pytest.raises(ValueError):
        bench._qualify(tmp_path / "task.yaml", 2, env)


def test_size_and_repetition_bounds_apply_before_runtime_probe():
    for sizes, reps in [((), 1), ((10, 10), 2), ((0,), 1), ((101,), 3), ((10,), 0)]:
        with pytest.raises(ValueError):
            bench.benchmark(sizes, reps)
