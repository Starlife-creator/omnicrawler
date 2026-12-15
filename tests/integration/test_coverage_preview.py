"""Exercise the real plan entry, not a queue adapter or a standalone solver."""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import stat
from pathlib import Path

import pytest
import yaml

from omnicrawler.cli import _handlers, _main
from omnicrawler.core import config, credentials, logging_utils


def _case(rows=None, budget=2):
    rows = rows or [["A", "B"], ["A", "B"], ["C"]]
    seeds = [f"https://example.org/PRIVATE{n}" for n in range(len(rows))]
    job = {
        "project": {"name": "PRIVATE", "workspace": "work/PRIVATE"},
        "source": {"kind": "crawl", "seeds": seeds},
        "crawl": {"strategy": "priority", "max_requests": budget, "max_pages": budget, "max_depth": 0},
        "http": {"retries": 0, "max_redirects": 0, "auto_browser_fallback": False},
        "egress": {"allowed_domains": ["example.org"]},
        "plugins": {"paths": [], "enabled_market_plugins": []},
        "incremental": {"skip_unchanged": False},
        "extract": {"mode": "html", "item_selector": "article", "deduplicate_by": ["sku"],
                    "fields": {"sku": {"selector": ".sku", "required": True}}},
    }
    manifest = {
        "version": 1, "snapshot": "PRIVATE-snapshot", "field": "sku", "units": "coordinator_submission",
        "weights": {"A": 1, "B": 1, "C": 1}, "roster": {"PRIVATE-group": ["A", "B"], "other": ["C"]},
        "floors": {"PRIVATE-group": 1, "other": 1},
        "candidates": [{"seed": seed, "members": members, "cost": 1}
                       for seed, members in zip(seeds, rows, strict=True)],
    }
    return job, manifest


@pytest.fixture
def offline(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    def denied(*args, **kwargs):
        pytest.fail("preview must not load the task, expand references, log paths, open a DB or use the network")

    for module, name in (
        (_handlers, "load_config"), (config, "load_config"), (config, "expand_env_checked"),
        (config, "resolve_secret_refs"), (credentials, "get_secret"), (_main, "_log_startup_paths"),
        (logging_utils, "_log_file_path"), (sqlite3, "connect"), (socket, "getaddrinfo"), (socket.socket, "connect"),
    ):
        monkeypatch.setattr(module, name, denied)
    task, data = Path("PRIVATE.yaml"), Path("PRIVATE.json")
    opened = []
    original = os.open

    def watch(path, flags, *args, **kwargs):
        if Path(path).name in (task.name, data.name):
            opened.append(Path(path).name)
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", watch)

    def run(job, manifest, *args, bad=False, reads=2, option=None):
        task.write_text(job if isinstance(job, str) else yaml.safe_dump(job), encoding="utf-8")
        data.write_text(manifest if isinstance(manifest, str) else json.dumps(manifest), encoding="utf-8")
        before = task.read_bytes(), data.read_bytes()
        cmd = ["plan", "-c", task.name, "--json", *(option or ["--coverage-preview", data.name]), *args]
        opened.clear()
        if bad:
            with pytest.raises(SystemExit) as exc:
                _main.main(cmd)
            assert exc.value.code == 2
        else:
            _main.main(cmd)
        out, err = capsys.readouterr()
        assert "PRIVATE" not in out + err and "example.org" not in out + err and str(tmp_path) not in out + err
        assert opened == [task.name, data.name][:reads]
        assert before == (task.read_bytes(), data.read_bytes())
        assert set(Path().iterdir()) == {task, data}
        report = json.loads(out)
        if bad:
            assert report["ok"] is False and report["exit_code"] == 2
        else:
            assert report["network_requests"] == 0 and report["execution_authorized"] is False
            assert report["changes_run_order"] is False
            assert all(report[item] is None for item in ("observed_members", "site_coverage", "successful_requests"))
        return report

    return run


def test_literal_slots_not_manifest_order_and_no_runtime_side_effects(offline):
    job, data = _case()
    data["candidates"].reverse()
    report = offline(job, data)
    assert report["status"] == "predicted" and report["method"] == "exact_subsets"
    fifo, choice = report["fifo"], report["recommendation"]
    assert fifo["slots"] == [1, 2] and fifo["distinct_members"] == 2 and not fifo["meets_floors"]
    assert choice["slots"] == [1, 3] and choice["distinct_members"] == 3 and choice["meets_floors"]
    assert fifo["minimum_fraction"] == 0 and choice["minimum_fraction"] == 1
    for limit in ("max_requests", "max_pages"):
        job, data = _case()
        job["crawl"][limit] = 1
        report = offline(job, data)
        assert report["budget"] == 1 and report["status"] == "infeasible_model"
        assert report["recommendation"] is None


def test_anonymous_group_numbers_follow_roster_not_floor_or_weight_order(offline):
    job, data = _case()
    data["floors"]["PRIVATE-group"] = 2
    expected = offline(job, data)
    data["floors"] = dict(reversed(data["floors"].items()))
    data["weights"] = dict(reversed(data["weights"].items()))
    assert offline(job, data) == expected
    data["roster"] = dict(reversed(data["roster"].items()))
    groups = offline(job, data)["fifo"]["groups"]
    assert [(g["group_slot"], g["covered"], g["size"], g["floor"]) for g in groups] == [
        (1, 0, 1, 1), (2, 2, 2, 2),
    ]


def test_exact_preserves_fifo_when_greedy_loses(offline):
    # Random(1214), case 25. The largest first gain takes slots 8, 1, 2 for just 32.
    rows = [[0, 9, 11], [1, 4, 5], [2, 3, 10], [8, 11], [2, 7, 9], [8, 10], [2, 6], [2, 3, 4, 8, 9]]
    job, data = _case([list(map(str, row)) for row in rows], 3)
    weights = {str(i): w for i, w in enumerate([5, 6, 0, 5, 5, 0, 1, 4, 2, 5, 4, 4])}
    data.update(weights=weights, roster={"all": list(weights)}, floors={"all": 0})
    report = offline(job, data)
    assert report["fifo"] == report["recommendation"]
    assert report["fifo"]["weight"] == 34 and report["fifo"]["slots"] == [1, 2, 3]


def test_large_disjoint_model_proves_floors_or_declines(offline):
    big, small = [f"PRIVATE-{n}" for n in range(120)], [f"s-{n}" for n in range(30)]
    job, data = _case([big[n:n + 2] for n in range(0, 120, 2)] + [[x] for x in small], 60)
    data.update(weights=dict.fromkeys(big + small, 1), roster={"big": big, "small": small},
                floors={"big": 80, "small": 20})
    report = offline(job, data)
    assert report["method"] == "disjoint_prefix" and report["status"] == "predicted"
    assert report["fifo"]["distinct_members"] == 120 and report["fifo"]["minimum_fraction"] == 0
    choice = report["recommendation"]
    assert choice["distinct_members"] == 100 and choice["minimum_fraction"] == pytest.approx(2 / 3)
    assert choice["slots"] == [*range(1, 41), *range(61, 81)]
    assert [g["covered"] for g in choice["groups"]] == [80, 20] and choice["meets_floors"]
    data["floors"]["big"] = 82
    report = offline(job, data)
    assert report["status"] == "infeasible_model" and report["recommendation"] is None
    data["floors"]["big"] = 80
    data["candidates"][1]["members"] = big[:2]
    report = offline(job, data)
    assert report["status"] == "unproven" and report["recommendation"] is None
    data["floors"]["big"] = 120
    report = offline(job, data)
    assert report["status"] == "infeasible_model" and report["method"] == "full_union_bound"
    del data["roster"]
    report = offline(job, data)
    assert report["status"] == "unknown" and report["recommendation"] is report["fifo"] is None


def test_nonunit_cost_cannot_be_ignored(offline):
    job, data = _case()
    data["candidates"][2]["cost"] = 2
    report = offline(job, data)
    assert report["status"] == "unsupported" and report["recommendation"] is report["fifo"] is None


@pytest.mark.parametrize("extra", [
    ["--share-preview", "PRIVATE2"], ["--compare", ""], ["--impact-run", "PRIVATE2"],
    ["--revision-run="], ["--output", ""], ["-o", "folder/PRIVATE2"], ["--config", "PRIVATE2"],
    ["--coverage-preview", "PRIVATE2"], ["--coverage-preview="], ["PRIVATE2"],
])
def test_conflicts_rejected_before_reading_either_file(offline, extra):
    offline(*_case(), *extra, bad=True, reads=0)


def test_even_abbreviated_or_debug_errors_do_not_echo_values_or_paths(offline, capsys):
    offline(*_case(), option=["--cov", "PRIVATE.json", "PRIVATE-EXTRA"], bad=True, reads=0)
    with pytest.raises(SystemExit) as exc:
        _main.main(["--log-level", "DEBUG", "plan", "-c", "PRIVATE.yaml", "--coverage-preview", "PRIVATE-missing"])
    assert exc.value.code == 2
    out, err = capsys.readouterr()
    assert "PRIVATE" not in out + err and "Traceback" not in out + err


def test_only_preview_parser_errors_are_hidden(offline, capsys):
    parser = _main.build_parser()
    for args, preview in (
        (["--log-level", "DEBUG", "plan", "-c", "PRIVATE", "--cov=PRIVATE", "PRIVATE-EXTRA"], True),
        (["plan", "--coverage-preview", "PRIVATE"], True),  # child parser: missing required config
        (["validate", "-c", "plan", "--coverage-preview", "OTHER"], False),
        (["plan", "-c", "job", "--coverage-OTHER"], False),
    ):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["--json", *args])
        assert exc.value.code == 2
        out, err = capsys.readouterr()
        message = json.loads(out)["error"]["message"]
        assert ("plan -c CONFIG --coverage-preview MANIFEST" in message) is preview
        assert "PRIVATE" not in out + err
        if not preview:
            assert "OTHER" in message


def test_task_page_limit_is_checked_before_reading_the_manifest(offline):
    job, data = _case()
    job["crawl"]["max_pages"] = 1_000_000
    assert offline(job, data)["budget"] == 2
    job["crawl"]["max_pages"] += 1
    offline(job, data, bad=True, reads=1)


def test_empty_path_is_not_normal_plan(offline):
    offline(*_case(), option=["--coverage-preview="], bad=True, reads=0)
    offline(*_case(), option=["--coverage-preview", "   "], bad=True, reads=0)


@pytest.mark.parametrize(("section", "field", "value"), [
    ("project", "name", "secret://PRIVATE"), ("project", "workspace", "${PRIVATE}"),
    ("plugins", "paths", ["PRIVATE"]), ("source", "file", "PRIVATE"),
    ("source", "kind", "rest"), ("source", "method", "POST"), ("http", "verify_tls", False),
    ("http", "retries", False), ("http", "resolve_dns", False), ("http", "respect_robots", False),
    ("http", "headers", {}), ("crawl", "max_depth", False), ("crawl", "max_pages", 0),
    ("crawl", "max_requests", 1.0), ("crawl", "priority_feedback", True), ("egress", "enabled", False),
    ("extract", "deduplicate_by", []), ("extract", "fields", {"sku": {"selector": "div", "required": 1}}),
])
def test_only_literal_static_job_before_opening_manifest(offline, section, field, value):
    job, data = _case()
    job[section][field] = value
    offline(job, data, bad=True, reads=1)


def test_bad_sources_and_yaml_are_not_dereferenced(offline):
    job, data = _case()
    raw = yaml.safe_dump(job)
    for text in (raw + "x: &name PRIVATE\ny: *name\n", raw + "source: {}\n", raw + "x: !!str PRIVATE",
                 raw + "extra: [", raw + "x: " + "[" * 1000, raw + "#" * (1 << 20)):
        offline(text, data, bad=True, reads=int(len(text) <= 1 << 20))
    for url in ("https://example.org/PRIVATE#f", "https://PRIVATE@example.org/a", "https://other.org/a",
                "https://example.org/a?PRIVATE", "http://example.org/a", "https://example.org/../PRIVATE"):
        job["source"]["seeds"][0] = data["candidates"][0]["seed"] = url
        offline(job, data, bad=True, reads=1)


def test_manifest_does_not_guess_members_or_echo_errors(offline):
    job, data = _case()
    raw = json.dumps(data)
    for text in (raw.replace('"cost": 1', '"cost": 0, "cost": 1'), raw.replace('"cost": 1', '"cost": NaN'),
                 raw.replace('"cost": 1', '"cost": true'), raw.replace('"version": 1', '"version": 1.0'),
                 raw.replace('"members": ["C"]', '"members": ["PRIVATE"]'), raw + "PRIVATE",
                 raw.replace("/PRIVATE0", "/PRIVATE2"),
                 raw.replace('"A", "B"', '"A", "A"'), raw.replace('"other": 1', '"other": 2'),
                 raw.replace('"snapshot": "PRIVATE-snapshot"', '"snapshot": "secret://PRIVATE"'),
                 raw.replace('"other": ["C"]', '"other": ["A", "C"]'), "[" * 5000):
        offline(job, text, bad=True)
    offline(job, raw + " " * (128 << 10), bad=True, reads=1)


def test_nonregular_manifest_never_opened(offline, monkeypatch):
    real_lstat = Path.lstat

    def pipe(path):
        meta = real_lstat(path)
        if path.name == "PRIVATE.json":
            return os.stat_result((stat.S_IFIFO, *meta[1:]))
        return meta

    monkeypatch.setattr(Path, "lstat", pipe)
    offline(*_case(), bad=True, reads=1)


def test_manifest_validation_suggestion_does_not_misdirect_to_task_yaml(offline):
    job, data = _case()
    graph = {"version": 1, "scope": "developer_synthetic", "nodes": [{"id": "PRIVATE-child"}]}
    wrong_input = offline(job, graph, bad=True)["error"]
    assert wrong_input["reason"] == "config_invalid" and wrong_input["is_retryable"] is False
    assert "静态种子" in wrong_input["suggestion"] and "依赖图" in wrong_input["suggestion"]
    assert "YAML" not in wrong_input["suggestion"] and "validate" not in wrong_input["suggestion"]

    # The task is still parsed and diagnosed first, independently of the supplied manifest.
    broken_job = offline("source: [", data, bad=True, reads=1)["error"]
    assert broken_job["reason"] == "config_invalid"
    assert "YAML 缩进" in broken_job["suggestion"]
    assert offline(job, data)["recommendation"]["distinct_members"] == 3
