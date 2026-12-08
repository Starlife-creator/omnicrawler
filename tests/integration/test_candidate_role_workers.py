"""Replay signed candidate operation shapes on a supported OS; no outside requests.

Set OMNI_TEST_MARKET_ROOT to explicitly enable these cross-repository tests.
No installation from the live market or production signing is performed.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path

import pytest

from omnicrawler.core.config import load_config
from omnicrawler.core.models import CrawlRequest, ExtractedRecord, FetchResult
from omnicrawler.pipeline.core import Pipeline
from omnicrawler.plugins import signing

VERSIONS = {
    "har-extract": "1.0.1", "json-schema-lite": "1.0.1", "natural-sort": "1.0.1",
    "retry-budget": "1.0.1", "sitemap-splitter": "1.0.1", "text-chunk": "1.0.1",
    "text-stats": "1.0.1", "url-rules": "1.0.1", "csv-io": "1.1.1", "diff-report": "1.1.1",
    "text-similarity": "1.1.1", "notify-webhook": "1.1.1",
}
URL = "https://fixture.invalid/local"


@pytest.mark.parametrize("name", VERSIONS)
def test_signed_candidate_native_roles(tmp_path, name):
    root = os.environ.get("OMNI_TEST_MARKET_ROOT")
    if not root:
        pytest.skip("Set OMNI_TEST_MARKET_ROOT for the strict market cross-check")
    version = VERSIONS[name]
    source = (Path(root) / "candidates" / "plugins" / name / version / "plugin.py").read_bytes()
    path = tmp_path / "plugins_installed" / name / "plugin.py"
    path.parent.mkdir(parents=True)
    path.write_bytes(source)
    private, public = signing.generate_keypair()
    trust = tmp_path / "fixture-key.pub.pem"
    trust.write_bytes(public)
    signing.sign_file(path, private)
    perms = ["records:read", "artifacts:write"] if name == "csv-io" else []
    cfg_path = tmp_path / "task.json"
    cfg_path.write_text(json.dumps({
        "project": {"name": "fixture", "workspace": "work"},
        "source": {"kind": "static_html", "seeds": [URL]}, "egress": {"enabled": False},
        "plugins": {"signature_policy": "strict", "paths": ["plugins_installed"], "trust_public_key": str(trust),
                    "enabled_market_plugins": [name], "permission_grants": {name: {"version": version,
                        "artifact_sha256": hashlib.sha256(source).hexdigest(), "permissions": perms}}},
    }), encoding="utf-8")
    cfg = load_config(cfg_path)
    req = CrawlRequest(URL)
    with Pipeline(cfg) as pipe:
        reg = pipe.registry
        assert name in [item.name for item in reg.plugins]

        def proc(body, options=None, role="processors", mime="application/json"):
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            fr = FetchResult(req, URL, 200, {"Content-Type": mime}, body, 0.01)
            result = getattr(reg, role)[name](cfg, options or {}).process(fr)
            assert not result.requests
            return [r.data for r in result.records]

        def transform(row, options=None):
            value = reg.transformers[name](cfg, options or {}).transform(ExtractedRecord(URL, "item", row))
            return value if isinstance(value, dict) else value.data

        if name == "csv-io":
            assert proc(b'id,name\r\n001,"a\nb"\r\n', mime="text/csv") == [{"id":"001","name":"a\nb"}]
            run = pipe.state.start_run("fixture", str(cfg_path))
            pipe.state.save_records(run, req, [ExtractedRecord(URL, "r", {"id": f"{i:03}"}) for i in range(105)])
            result = reg.exporters[name](cfg, pipe.state, run, {"name":"candidate.csv"})
            assert result["count"] == 105
            artifact = result["artifact"]
            file, = (cfg.workspace / "output").rglob("candidate.csv")
            raw = file.read_bytes()
            assert hashlib.sha256(raw).hexdigest() == artifact["sha256"]
            assert {r["id"] for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))} == {
                f"{i:03}" for i in range(105)}
        elif name == "diff-report":
            assert proc({"previous": [{"key":"x"}], "current":[{"key":"x","n":None}]})[0]["changed"] == [
                {"key":"x","fields":["n"]}]
        elif name == "har-extract":
            har = {"log":{"entries":[{"_resourceType":"xhr", "request":{"url":"https://fixture.invalid/private","method":"GET"},
                                     "response":{"status":200,"content":{"text":"private"}}}]}}
            for role in ("processors", "parsers"):
                assert proc(har, role=role) == [{"method":"GET","status":200,"resource_type":"xhr","time_ms":None}]
        elif name == "json-schema-lite":
            rows = proc([{"id":1},{"title":"x"}], {"schema":{"type":"object","required":["title"]}})
            assert rows[0]["_schema_errors"] and rows[1] == {"title":"x"}
        elif name == "natural-sort":
            rows = proc([{"title":v} for v in ("v01","v1","v10","v2")])
            assert [r["title"] for r in rows] == ["v01","v1","v2","v10"]
        elif name == "notify-webhook":
            assert proc({"status":"partial_success"})[0]["delivery_status"] == "preview_only"
            assert proc({"status":"running"}) == []
        elif name == "retry-budget":
            assert proc({"attempt":1,"status":429,"retry_after":7},{"jitter":0})[0]["delay_seconds"] == 7
        elif name == "sitemap-splitter":
            for role in ("processors","parsers"):
                assert proc(b"<urlset><url><loc>page</loc></url></urlset>",role=role,mime="application/xml")[0][
                    "loc"] == "https://fixture.invalid/page"
        elif name == "text-chunk":
            rows = proc([{"book":"x","text":"short sentence."}])
            assert len(rows) == 1 and rows[0]["book"] == "x" and rows[0]["_chunk_end"] == 15
        elif name == "text-similarity":
            assert proc({"before":"abc","after":"abc"})[0]["ratio"] == 1
        elif name == "text-stats":
            assert transform({"text":"中英 abc","sku":"0001"})["_text_stats"]["words"] == 3
        elif name == "url-rules":
            assert transform({"url":"/old/a"},{"rules":[{"kind":"prefix","match":"/old","replace":"/new"}]}) == {
                "url":"/new/a"}
        else:
            pytest.fail("every declared candidate must have an actual assertion")
