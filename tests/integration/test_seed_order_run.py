"""Equal-budget synthetic service executions: only DNS and wire responses are in memory."""
from __future__ import annotations

import hashlib
import json
import runpy
import socket
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing, contextmanager
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.response import addinfourl

import pytest

from omnicrawler.commands import run_task
from omnicrawler.core.utils import user_agent
from omnicrawler.services.application_service import ApplicationService

_SCRIPT = Path(__file__).resolve().parents[2] / "examples/seed_coverage/run_seed_order.py"
_ROBOTS = "https://example.org/robots.txt"
_A, _B, _C = ("https://example.org/" + tail for tail in "abc")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _snapshot(root):
    return {p.relative_to(root): (_sha(p.read_bytes()), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


@contextmanager
def _wire(case="", stop=None):
    calls = []

    def resolve(host, port, *args, **kwargs):
        assert host == "example.org" and port in (None, 443)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    def fetch(_self, request, *args, **kwargs):
        url = request.full_url
        assert request.get_method() == "GET" and request.data is None
        calls.append(url)
        if url == _ROBOTS:
            if stop:
                stop()
            body = b"User-agent: *\nDisallow: /c\n" if case == "blocked" else b"User-agent: *\nAllow: /\n"
            mime = "text/plain"
        else:
            assert url in (_A, _B, _C)
            if url == _C and case == "404":
                raise urllib.error.HTTPError(url, 404, "missing", Message(), BytesIO(b"Unavailable"))
            members = ["1", "2"] if url != _C else {"empty": [], "unknown": ["9"]}.get(case, ["3"])
            html = "".join(f'<article><b class="sku">{item}</b></article>' for item in members)
            body = f"<html><body>{html}</body></html>".encode()
            mime = "text/html; charset=utf-8"
        headers = Message()
        headers["Content-Type"] = mime
        headers["Content-Length"] = str(len(body))
        return addinfourl(BytesIO(body), headers, url, 200)

    with (patch("socket.getaddrinfo", resolve), patch.object(urllib.request.OpenerDirector, "open", fetch),
          patch("socket.socket.connect", side_effect=AssertionError("real network access"))):
        yield calls


@pytest.fixture
def fixture_job(tmp_path, capsys):
    script = runpy.run_path(str(_SCRIPT))
    task = tmp_path / "job.yaml"
    roster = tmp_path / "manifest.json"
    job = {
        "project": {"root": ".", "workspace": "work", "name": "Synthetic"},
        "source": {"kind": "crawl", "seeds": [_A, _B, _C]},
        "crawl": {"max_pages": 2, "max_requests": 2, "strategy": "priority", "max_depth": 0},
        "http": {"retries": 0, "max_redirects": 0, "auto_browser_fallback": False,
                 "user_agent": user_agent(profile="polite_bot")},
        "egress": {"allowed_domains": ["example.org"], "allowed_schemes": ["https"],
                   "allowed_ports": [443], "maximum_requests": 3},
        "extract": {"mode": "html", "item_selector": "article", "deduplicate_by": ["sku"],
                    "fields": {"sku": {"selector": ".sku", "required": True}}},
        "plugins": {"paths": [], "enabled_market_plugins": []}, "incremental": {"skip_unchanged": False},
        "outputs": {"jsonl": True, "csv": True, "xlsx": False},
    }
    members = {"version": 1, "units": "coordinator_submission", "snapshot": "test", "field": "sku",
               "weights": {"1": 1, "2": 1, "3": 1}, "roster": {"main": ["1", "2"], "small": ["3"]},
               "floors": {"small": 1, "main": 1},
               "candidates": [{"seed": url, "cost": 1, "members": ["3"] if url == _C else ["1", "2"]}
                              for url in [_C, _B, _A]]}
    task.write_bytes(json.dumps(job).encode())
    roster.write_bytes(json.dumps(members).encode())

    def invoke(*flags, expect=0):
        capsys.readouterr()
        rc = script["main"]([str(task), str(roster), "chosen", *flags])
        out, err = capsys.readouterr()
        assert rc == expect, err
        if out:
            return json.loads(out)
        assert json.loads(err.splitlines()[-1]) == {"status": "unverified", "observed": None}
        return None

    return task, roster, invoke


def test_equal_inputs_ordinary_vs_new_run_and_unchanged_prior_workspace(tmp_path, fixture_job):
    task, roster, invoke = fixture_job
    with _wire() as regular:
        baseline = run_task.execute(str(task), "run", strict=True)
    assert baseline["status"] == "succeeded" and regular[0] == _ROBOTS and sorted(regular[1:]) == [_A, _B]
    original = tmp_path / "work"
    delivered = (original / "output/records.jsonl").read_bytes()
    assert {json.loads(row)["data"]["sku"] for row in delivered.splitlines()} == {"1", "2"}
    old = _snapshot(original)
    preview = invoke()
    plan = preview["plan"]
    assert preview["observed"] is None and not (tmp_path / "chosen").exists()
    assert plan["queue_slots"] == [1, 3, 2] and plan["fifo"]["meets_floors"] is False
    assert plan["task_sha256"] == _sha(task.read_bytes()) and plan["manifest_sha256"] == _sha(roster.read_bytes())
    with _wire() as ordered:
        result = invoke("--confirm", preview["confirm_sha256"])
    assert ordered[0] == _ROBOTS and sorted(ordered[1:]) == [_A, _C]
    assert result["status"] == "verified" and result["observed"]["distinct_members"] == 3
    assert [g["covered"] for g in result["observed"]["groups"]] == [2, 1]
    assert result["egress"]["authorized_total"] == result["egress"]["audit_response_total"] == 3
    changed = tmp_path / "chosen"
    assert result == json.loads((changed / "receipt.json").read_bytes())
    assert result["plan_sha256"] == _sha((changed / "plan.json").read_bytes()) == preview["confirm_sha256"]
    assert _sha((changed / "task.json").read_bytes()) == plan["derived_sha256"]
    with closing(sqlite3.connect((changed / "work/state.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("SELECT url,priority,depth,status FROM frontier ORDER BY id").fetchall() == [
            (_A, 0, 0, "done"), (_C, 0, 0, "done"), (_B, 0, 0, "pending")]
    everything = _snapshot(tmp_path)
    with patch.object(run_task, "execute", side_effect=AssertionError("stale run")):
        assert invoke("--confirm", preview["confirm_sha256"], expect=1) is None
    assert _snapshot(tmp_path) == everything and _snapshot(original) == old


@pytest.mark.parametrize("case", ["blocked", "404", "empty", "unknown"])
def test_fewer_delivered_than_promised_never_tops_up(fixture_job, case):
    _, _, invoke = fixture_job
    approved = invoke()
    with _wire(case) as calls:
        result = invoke("--confirm", approved["confirm_sha256"], expect=1)
    assert calls[0] == _ROBOTS and sorted(calls[1:]) == ([_A] if case == "blocked" else [_A, _C])
    assert result["egress"]["authorized_main"] == len(calls) - 1
    assert result["status"] == "below_floor" and approved["plan"]["predicted"]["distinct_members"] == 3
    measured = result["observed"]
    assert measured["submitted"] == 2 and measured["distinct_members"] == 2
    assert measured["outside_roster"] == int(case == "unknown")
    assert measured["meets_floors"] is False and measured["groups"][1]["covered"] == 0


@pytest.mark.parametrize("issue", [
    "cost", "unknown", "infeasible", "ambiguous", "offsite", "egress", "retry", "alias", "config_changed",
    "roster_changed", "extra", "duplicate", "auth", "changed_budget", "no_floor", "implicit_http", "robots",
])
def test_refuse_before_runtime_and_new_directory(tmp_path, fixture_job, issue):
    task, roster, invoke = fixture_job
    prior = invoke()["confirm_sha256"]
    job, model = json.loads(task.read_bytes()), json.loads(roster.read_bytes())
    if issue == "cost":
        model["candidates"][0]["cost"] = 2
    elif issue == "unknown":
        del model["roster"]
    elif issue == "infeasible":
        model["candidates"][0]["members"] = ["1"]
    elif issue == "ambiguous":
        model["roster"]["small"].append("1")
    elif issue == "offsite":
        model["candidates"][0]["seed"] = "https://example.net/c"
    elif issue == "egress":
        job["egress"]["maximum_requests"] = 4
    elif issue == "robots":
        job["source"]["seeds"][2] = model["candidates"][0]["seed"] = _ROBOTS
    elif issue == "retry":
        job["http"]["retries"] = 1
    elif issue == "alias":
        job["project"]["workspace"] = "prior"
    elif issue == "config_changed":
        job["extract"]["fields"]["sku"]["selector"] = ".new"
    elif issue == "roster_changed":
        model["snapshot"] = "another"
    elif issue == "extra":
        job["crawl"]["priority_feedback"] = True
    elif issue == "auth":
        job["source"]["headers"] = {"X-Demo": "unsupported"}
    elif issue == "changed_budget":
        job["crawl"]["max_pages"] = 3
    elif issue == "no_floor":
        model["floors"]["small"] = 0
    elif issue == "implicit_http":
        del job["egress"]["allowed_ports"]
    task.write_bytes(json.dumps(job).encode())
    roster.write_bytes(json.dumps(model).encode())
    if issue == "duplicate":
        roster.write_bytes(b'{"version":1,' + roster.read_bytes()[1:])
    with patch.object(run_task, "execute", side_effect=AssertionError("unexpected runtime")):
        if issue not in ("config_changed", "roster_changed"):
            assert invoke(expect=1) is None
        assert invoke("--confirm", prior, expect=1) is None
    assert not (tmp_path / "chosen").exists()


def test_cancellation_has_no_inferred_coverage_and_cannot_resume_here(tmp_path, fixture_job):
    _, _, invoke = fixture_job
    preview = invoke()
    derived = tmp_path / "chosen/task.json"
    with _wire(stop=lambda: ApplicationService(derived).stop()):
        result = invoke("--confirm", preview["confirm_sha256"], expect=1)
    assert result["status"] == "cancelled" and result["observed"] is None
    assert not (tmp_path / "chosen/work/output/records.jsonl").exists()
    with pytest.raises(SystemExit) as err:
        invoke("--resume")
    assert err.value.code == 2


def test_family_floor_precedes_overall_volume_without_runtime(tmp_path, fixture_job):
    task, roster, invoke = fixture_job
    job, manifest = json.loads(task.read_bytes()), json.loads(roster.read_bytes())
    main, small = [str(i) for i in range(120)], [f"minor_{i}" for i in range(60, 90)]
    pages = [main[2*i:2*i+2] for i in range(60)] + [[item] for item in small]
    urls = [f"https://example.org/row{i+1}" for i in range(90)]
    job["source"]["seeds"] = urls
    job["crawl"].update(max_pages=60, max_requests=60)
    job["egress"]["maximum_requests"] = 61
    manifest.update(weights=dict.fromkeys(main + small, 1), roster={"main": main, "small": small},
                    floors={"small": 20, "main": 80},
                    candidates=[{"seed": url, "members": items, "cost": 1}
                                for url, items in zip(urls, pages, strict=True)][::-1])
    task.write_bytes(json.dumps(job).encode())
    roster.write_bytes(json.dumps(manifest).encode())
    with patch.object(run_task, "execute", side_effect=AssertionError("not approved")):
        plan = invoke()["plan"]
        assert plan["fifo"]["distinct_members"] == 120 and plan["fifo"]["minimum_fraction"] == 0
        assert plan["predicted"]["distinct_members"] == 100
        assert [g["covered"] for g in plan["predicted"]["groups"]] == [80, 20]
        assert plan["predicted"]["minimum_fraction"] == pytest.approx(2/3)
        # Once overlapping, this exceeds the bounded exact model. Do not quietly revert to FIFO.
        manifest["candidates"][1]["members"] = manifest["candidates"][0]["members"]
        roster.write_bytes(json.dumps(manifest).encode())
        assert invoke(expect=1) is None
    assert not (tmp_path / "chosen").exists()


@pytest.mark.parametrize("file", ["task.json", "work/output/records.jsonl", "work/output/records.csv"])
def test_post_run_drift_never_creates_verified_receipt(tmp_path, fixture_job, monkeypatch, file):
    _, _, invoke = fixture_job
    approval = invoke()["confirm_sha256"]
    original = run_task.execute

    def disturbed(*args, **kwargs):
        result = original(*args, **kwargs)
        target = tmp_path / "chosen" / file
        data = target.read_bytes()
        changed = (data.replace(b'"maximum_requests":3', b'"maximum_requests":6')
                   if file == "task.json" else data.replace(b"https://example.org/c", b"https://example.org/z"))
        assert changed != data
        target.write_bytes(changed)
        return result

    monkeypatch.setattr(run_task, "execute", disturbed)
    with _wire():
        assert invoke("--confirm", approval, expect=1) is None
    assert not (tmp_path / "chosen/receipt.json").exists()


def test_confirmation_is_local_to_exact_paths_and_requested_new_directory(tmp_path, fixture_job):
    task, roster, invoke = fixture_job
    approval = invoke()["confirm_sha256"]
    script = runpy.run_path(str(_SCRIPT))
    duplicate = tmp_path / "another.json"
    duplicate.write_bytes(roster.read_bytes())
    previous = _snapshot(tmp_path)
    with patch.object(run_task, "execute", side_effect=AssertionError("unexpected run")):
        for manifest, folder in [(roster, "other"), (duplicate, "chosen"), (roster, "CON"), (roster, "work")]:
            with pytest.raises(ValueError):
                script["run"](task, manifest, folder, approval)
    assert _snapshot(tmp_path) == previous and not any(item.is_dir() for item in tmp_path.iterdir())
