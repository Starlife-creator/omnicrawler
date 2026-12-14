"""Actual ApplicationService, in-memory wire fixtures. Never fetch any notice in this test."""
from __future__ import annotations

import hashlib
import json
import runpy
import socket
import sqlite3
import urllib.request
from contextlib import closing, contextmanager
from email.message import Message
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.response import addinfourl

import pytest

from omnicrawler.services.application_service import ApplicationService
from omnicrawler.services.tender_review import review_tenders

from .test_dila_tender_review import _BASE, _IDS, _PROC, _xml

_EXAMPLE = Path(__file__).resolve().parents[2] / "examples/announcement_changes/collect_missing_notice.py"
_HOST = "echanges.dila.gouv.fr"
_ROBOTS = f"https://{_HOST}/robots.txt"
_OLD, _NEW = (f"{_BASE}0{i}/31-10{i}.xml" for i in (1, 2))
_EMPTY = {"main_including_redirects": 0, "robots": 0, "total": 0}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _snapshot(root):
    return {p.relative_to(root): (_sha(p.read_bytes()), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


@contextmanager
def _wire(data, *, deny=False):
    seen = []

    def offline_dns(host, port, *args, **kwargs):
        assert host == _HOST and port in (None, 443)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    def offline_open(_self, request, *args, **kwargs):
        url = request.full_url
        assert request.get_method() == "GET" and request.data is None
        seen.append(url)
        if url == _ROBOTS:
            body = b"User-agent: *\nDisallow: /\n" if deny else b"User-agent: *\nAllow: /\n"
            mime = "text/plain"
        else:
            body = data[url]
            mime = "text/xml"
        headers = Message()
        headers["Content-Type"] = mime
        headers["Content-Length"] = str(len(body))
        return addinfourl(BytesIO(body), headers, url, 200)

    with (patch("socket.getaddrinfo", offline_dns), patch.object(urllib.request.OpenerDirector, "open", offline_open),
          patch("socket.socket.connect", side_effect=AssertionError("live connection"))):
        yield seen


@pytest.fixture
def pair(tmp_path, capsys):
    script = runpy.run_path(str(_EXAMPLE))
    prior = tmp_path / "prior"
    prior.mkdir()
    config = prior / "task.json"
    config.write_text(json.dumps(script["settings"](_OLD)), encoding="utf-8")
    with _wire({_OLD: _xml(0).encode()}) as calls:
        result = ApplicationService(config).run()
    assert calls == [_ROBOTS, _OLD] and result["status"] == "succeeded"
    receipt = {"workspace": "prior/work", "run_id": result["run_id"], "sha256": _sha(_xml(0).encode())}
    task = {"version": 1, "procedure": _PROC, "notices": [
        {"idweb": "31-101", "revision": _IDS[0] + "-01", "source": _OLD, "receipt": receipt},
        {"idweb": "31-102", "revision": _IDS[1] + "-01", "source": _NEW},
    ]}
    path = tmp_path / "frozen.json"

    def invoke(*, collect=True, reject=False, digest=None):
        path.write_bytes(json.dumps(task).encode())
        initial = path.read_bytes()
        flags = ["--collect-one"] if collect else []
        capsys.readouterr()
        rc = script["main"]([str(path), "--manifest-sha256", digest or _sha(initial), *flags])
        out, err = capsys.readouterr()
        assert path.read_bytes() == initial
        if reject:
            assert rc == 1 and out == "" and json.loads(err.splitlines()[-1]) == {"status": "not_verified", "requests": None}
            return None
        assert rc == 0
        report = json.loads(out)
        assert report["manifest_sha256"] == _sha(initial) and report["freshness_checked"] is False
        assert report["source_identity_authenticated"] is False
        return report

    return task, invoke


def _no_runtime():
    return patch("omnicrawler.services.application_service.ApplicationService", side_effect=AssertionError("started"))


def test_only_new_receipt_reaches_service_then_no_work(pair, tmp_path):
    task, invoke = pair
    old = _snapshot(tmp_path / "prior")
    with _no_runtime():
        preview = invoke(collect=False)
    assert preview["status"] == "would_collect_one" and preview["selected"] == ["31-102"]
    assert preview["runtime_started"] is False and preview["requests"] == _EMPTY
    with _wire({_NEW: _xml(1).encode()}) as calls:
        report = invoke()
    assert calls == [_ROBOTS, _NEW]
    assert report["runtime_started"] is True and report["status"] == "collected_one"
    assert report["requests"] == {"main_including_redirects": 1, "robots": 1, "total": 2}
    assert report["new_receipt"]["sha256"] == _sha(_xml(1).encode())
    assert _snapshot(tmp_path / "prior") == old
    # No parser shortcut. Use exactly the two archived XML originals via the ordinary review service.
    recipe = tmp_path / "review.json"
    recipe.write_text(json.dumps(report["review_input"]), encoding="utf-8")
    preview = review_tenders(recipe)
    assert preview["affected_lots"] == ["LOT-0002"]
    output = tmp_path / "reviewed.json"
    saved = review_tenders(recipe, confirm=preview["confirm_sha256"], with_baseline=True, output=output)
    artifact = json.loads(output.read_bytes())
    assert saved["sha256"] == _sha(output.read_bytes())
    assert [row["fields"]["wall_deadline"]["sha256"] for row in artifact["records"]] == [
        _sha(_xml(0).encode()), _sha(_xml(1).encode()), _sha(_xml(0).encode())]
    stable = _snapshot(tmp_path)
    with _no_runtime():
        invoke(reject=True)  # Same stale approval must not re-run or overwrite.
        task["notices"][1]["receipt"] = report["new_receipt"]
        repeat = invoke()
    assert repeat["status"] == "complete_for_manifest" and repeat["selected"] == []
    assert repeat["verified_before"] == 2 and repeat["runtime_started"] is False and repeat["requests"] == _EMPTY
    assert repeat["review_input"] == report["review_input"]
    after = _snapshot(tmp_path)
    assert after.pop(Path("frozen.json")) != stable.pop(Path("frozen.json")) and after == stable


@pytest.mark.parametrize("issue", [
    "digest", "receipt", "late_blank", "shift", "wrong_host", "repeated_id", "data", "forged_digest",
    "duplicate", "checkpoint", "failed", "missing", "url", "date", "workspace", "run", "count",
    "summary", "method", "wrong_project", "raw_missing", "previous_run", "invalid_checkpoint",
])
def test_untrusted_history_is_neither_a_hit_nor_authority_to_refetch(pair, tmp_path, issue):
    task, invoke = pair
    old, new = task["notices"]
    work = tmp_path / "prior/work"
    if issue == "receipt":
        del old["receipt"]
    elif issue == "late_blank":
        new["receipt"] = {}
    elif issue == "shift":
        new["source"] = _NEW.replace("31-102", "31-103")
    elif issue == "wrong_host":
        new["source"] = _NEW.replace(_HOST, "example.org")
    elif issue == "repeated_id":
        new["revision"] = old["revision"]
    elif issue == "workspace":
        old["receipt"]["workspace"] = "../work"
    elif issue == "run":
        old["receipt"]["run_id"] = "a" * 32
    elif issue == "forged_digest":
        old["receipt"]["sha256"] = "0" * 64
    elif issue == "wrong_project":
        task["procedure"] = _IDS[1]
    elif issue == "raw_missing":
        path, = (work / "raw").glob("*.xml")
        path.unlink()
    elif issue == "previous_run":
        new["receipt"] = old["receipt"].copy()
    elif issue == "data":
        path, = (work / "raw").glob("*.xml")
        path.write_bytes(path.read_bytes().replace(b"31-101", b"31-189"))
    elif issue == "date":
        old["source"] = _OLD.replace("07/01", "06/30")
    elif issue == "count":
        task["notices"].append(new)
    elif issue != "digest":
        with closing(sqlite3.connect(work / "state.sqlite3")) as db:
            if issue == "duplicate":
                db.execute("INSERT INTO responses(run_id,request_fingerprint,url,final_url,status_code,size_bytes,"
                           "content_sha256,changed,fetched_at) SELECT run_id,request_fingerprint,url,final_url,"
                           "status_code,size_bytes,content_sha256,changed,fetched_at FROM responses")
            elif issue == "checkpoint":
                db.execute("DELETE FROM stage_checkpoints WHERE stage='fetch'")
            elif issue == "failed":
                db.execute("UPDATE runs SET status='failed'")
            elif issue == "missing":
                db.execute("DELETE FROM responses")
            elif issue == "url":
                db.execute("UPDATE responses SET final_url=?", (_NEW,))
            elif issue == "method":
                db.execute("UPDATE responses SET request_fingerprint=?", ("f" * 64,))
            elif issue == "summary":
                db.execute("UPDATE runs SET summary_json='{}'")
            elif issue == "invalid_checkpoint":
                db.execute("UPDATE stage_checkpoints SET payload_json='{}' WHERE stage='fetch'")
            db.commit()
    before = _snapshot(work)
    with _no_runtime():
        invoke(reject=True, digest="a" * 64 if issue == "digest" else None)
    assert _snapshot(work) == before and not (tmp_path / "notice-31-102").exists()


@pytest.mark.parametrize("refusal", ["robots", "unlinked", "wrong_xml"])
def test_missing_is_not_always_allowed_or_verified(pair, tmp_path, refusal):
    _, invoke = pair
    body = _xml(1)
    if refusal == "unlinked":
        body = body.replace(_IDS[0], _IDS[1])
    if refusal == "wrong_xml":
        body = _xml(0)
    old = _snapshot(tmp_path / "prior")
    with _wire({_NEW: body.encode()}, deny=refusal == "robots") as calls:
        invoke(reject=True)
    assert calls == ([_ROBOTS] if refusal == "robots" else [_ROBOTS, _NEW])
    assert _snapshot(tmp_path / "prior") == old


def test_oversize_but_valid_fetch_checkpoint_does_not_start_runtime(pair, tmp_path, monkeypatch):
    _, invoke = pair
    work = tmp_path / "prior/work"
    # Valid JSON with an identical decoded value: reject the oversized bytes before loading.
    with closing(sqlite3.connect(work / "state.sqlite3")) as db:
        db.execute("UPDATE stage_checkpoints SET payload_json=payload_json || ? "
                   "WHERE stage='fetch' AND idempotency_key NOT LIKE 'step:%'", (" " * 65536,))
        db.commit()
    original = json.loads

    def bounded(data, *args, **kwargs):
        if isinstance(data, str) and data.endswith(" " * 65536):
            pytest.fail("oversized checkpoint reached JSON decoding")
        return original(data, *args, **kwargs)

    monkeypatch.setattr(json, "loads", bounded)
    before = _snapshot(work)
    with _no_runtime():
        invoke(reject=True)
    assert _snapshot(work) == before and not (tmp_path / "notice-31-102").exists()
