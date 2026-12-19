"""Host projection only: intercept the call boundary, never launch a worker."""
from __future__ import annotations

import base64
import hashlib
import json
from types import SimpleNamespace

import pytest

from omnicrawler.core.models import CrawlRequest, FetchResult
from omnicrawler.core.plugin_record_batch import BatchProducer
from omnicrawler.plugins import plugin_subprocess_adapter as adapter


@pytest.mark.parametrize("body", [None, b"", b"\x00\xff" * 4096], ids=["none", "empty", "binary"])
@pytest.mark.parametrize("mode", ["fetch", "auth", "request_hook", "result_hook",
                                  "processor", "parser", "extractor", "batch"])
def test_only_encode_bodies_the_adapter_actually_sends(tmp_path, monkeypatch, mode, body):
    req = CrawlRequest("https://source.invalid/a", "POST", {"Cookie": "fixture", "Accept": "text/plain"},
                       body, "api", priority=1.5, depth=2, meta={"label": "文本"})
    result = FetchResult(req, req.url, 200, {"set-cookie": "fixture", "content-type": "text/plain"},
                         b"hello", 0.25)
    calls, encoded = [], []

    def encode(value):
        encoded.append(len(value))
        return base64.b64encode(value)

    def capture(_host, operation, payload):
        calls.append((operation, payload))
        if operation == "auth.prepare":
            return {"request": payload["request"]}
        if operation == "fetcher.fetch":
            return {"status": 200}
        if "record_batch_offer" in payload:
            return {"record_batch": {"version": 1, "dataset": "parts", "rows": []}}
        return {"records": []}

    monkeypatch.setattr(adapter, "base64", SimpleNamespace(b64encode=encode, b64decode=base64.b64decode))
    monkeypatch.setattr(adapter._SubprocessSessionHost, "call", capture)
    producer = BatchProducer("fixture", "1.0.0", "0" * 64, ("parts",))
    host = adapter._SubprocessSessionHost(tmp_path, "fixture", permissions=set(), batch_producer=producer)
    expected = {"url": req.url, "method": "POST", "headers": {"Cookie": "<redacted>", "Accept": "text/plain"}}
    if mode == "fetch":
        adapter.SubprocessFetcherAdapter(host).fetch(req)
        expected.update(headers=dict(req.headers), body_b64=base64.b64encode(body).decode() if body else None)
    elif mode == "auth":
        assert adapter.SubprocessAuthProviderAdapter(host).prepare(req) == req
    elif mode == "request_hook":
        adapter.SubprocessHookAdapter(host).callback("before_fetch")(request=req)
    elif mode == "result_hook":
        adapter.SubprocessHookAdapter(host).callback("after_fetch")(result=result)
    elif mode == "batch":
        adapter.SubprocessProcessorAdapter(host).process_batch(result, ("fixture", "parts"), "r")
    else:
        adapter.SubprocessProcessorAdapter(host, operation=mode + ".process").process(result)
    assert host._session is None
    (_, payload), = calls
    expected.update(kind="api", render=False, priority=1.5, depth=2, parent_url=None, meta=dict(req.meta))
    if mode == "auth":
        expected.update(body_bytes=len(body or b""), body_sha256=hashlib.sha256(body or b"").hexdigest())
    request = payload.get("result", payload)["request"]
    assert json.dumps(request, ensure_ascii=False) == json.dumps(expected, ensure_ascii=False)
    assert req.headers["Cookie"] == "fixture" and req.body is body
    if mode in {"processor", "parser", "extractor", "batch", "result_hook"}:
        projected = payload["result"]
        assert projected["headers"] == {"set-cookie": "<redacted>", "content-type": "text/plain"}
        assert projected["content_hash"] == hashlib.sha256(result.body).hexdigest()
        assert projected["body_bytes"] == len(result.body)
        if mode == "result_hook":
            assert "body_b64" not in projected and not encoded
        else:
            assert base64.b64decode(projected["body_b64"]) == result.body
            assert encoded == [len(result.body)]
    else:
        assert encoded == ([len(body)] if mode == "fetch" and body else [])


def test_projection_preserves_rejection_of_malformed_request_body():
    request = CrawlRequest("https://source.invalid/a")
    # A non-binary value from an out-of-contract caller must not become a valid summary.
    request.body = "invalid"  # type: ignore[assignment]
    result = FetchResult(request, request.url, 200, {}, b"", 0.1)
    with pytest.raises(TypeError):
        adapter.result_to_dict(result, include_body=False)
