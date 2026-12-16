from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from omnicrawler.core.browser_capture import capture_origin
from omnicrawler.core.config import AppConfig, load_config
from omnicrawler.core.errors import ConfigParseError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.fetching.browser_fetcher import PlaywrightPool
from omnicrawler.security.policy import NetworkTargetPolicy


class _FakeResponse:
    def __init__(
        self,
        url: str = "https://api.example.org/x",
        headers: dict | None = None,
        body: bytes | None = None,
        status: int = 200,
        method: str = "GET",
        resource_type: str = "xhr",
    ) -> None:
        self.url = url
        self.headers = headers or {}
        self._body = body if body is not None else b'{"a": 1}'
        self.status = status
        self._method = method
        self.resource_type = resource_type

    @property
    def request(self):
        return _FakeRequest(self._method, self.url)

    def body(self):
        return self._body


class _FakeRequest:
    def __init__(self, method: str, url: str) -> None:
        self.method = method
        self.post_data = None
        self.resource_type = "xhr"

    @property
    def headers(self):
        return {"accept": "application/json", "cookie": "secret=1"}


class _FakeEgress:
    def __init__(self) -> None:
        self.recorded = 0

    def record_response(self, size: int, url: str) -> None:
        self.recorded += size


def _pool(tmp_path: Path, **overrides) -> PlaywrightPool:
    workspace = tmp_path / "work"
    config_path = tmp_path / "project.yaml"
    data = {
        "project": {"name": "t", "workspace": str(workspace)},
        "source": {"kind": "incremental", "seeds": []},
        "http": {"allow_private_network": True},
    }
    data.update(overrides)
    config_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    config = AppConfig(config_path, tmp_path, yaml.safe_load(config_path.read_text(encoding="utf-8")), workspace)
    return PlaywrightPool(config, NetworkTargetPolicy(config), size=0)


def test_capture_respects_per_response_and_total_limit(tmp_path: Path) -> None:
    """S1.3.6: content-length 声明的超大响应在读取前即被拒止。"""
    fetcher = _pool(tmp_path)
    egress = _FakeEgress()
    fetcher.egress = egress  # type: ignore[assignment]

    output: list[dict] = []
    huge = _FakeResponse(
        headers={"content-type": "application/json", "content-length": "999999999"},
        body=b'{"big": true}',
    )
    fetcher._capture_response(huge, output, document_url="https://api.example.org/")
    assert output and output[0].get("capture_skipped") == "size_limit"
    assert egress.recorded == 0  # 未读取 body 也未计入预算


def test_capture_total_budget_checked_before_read(tmp_path: Path) -> None:
    fetcher = _pool(tmp_path, browser={"max_api_capture_bytes": 100})
    output: list[dict] = []

    first = _FakeResponse(body=b'{"only": 1}')
    fetcher._capture_response(first, output, document_url="https://api.example.org/")
    assert output[0].get("captured_bytes") == 11

    # 剩余预算不足以容纳声明的大小 → 直接拒止
    second = _FakeResponse(
        headers={"content-type": "application/json", "content-length": "999"},
        body=b'{"second": true}',
    )
    fetcher._capture_response(second, output, document_url="https://api.example.org/")
    assert output[1].get("capture_skipped") == "size_limit"


def test_capture_keeps_safe_request_headers_only(tmp_path: Path) -> None:
    """S1.3.4: 捕获的 request_headers 只保留安全子集，不含凭据。"""
    fetcher = _pool(tmp_path)
    output: list[dict] = []
    resp = _FakeResponse(headers={"content-type": "application/json"}, body=b'{"ok": 1}')
    fetcher._capture_response(resp, output, document_url="https://api.example.org/")
    headers = output[0]["request_headers"]
    assert headers == {"accept": "application/json"}
    assert "authorization" not in headers


@pytest.mark.parametrize("url,allowed", [
    ("https://EXAMPLE.org:443/item?q=1", True),
    ("https://example.org/list", True),
    ("http://example.org/item", False),
    ("https://example.org:9443/data", False),
    ("https://example.org.attached.invalid/data", False),
    ("https://api.example.org/data", False),
    ("https://example.org@other.example/data", False),
    ("https://api.example.net:8443/items", True),
    ("https://api.example.net/items", False),
    ("https://cdn.api.example.net:8443/items", False),
])
def test_capture_matches_exact_document_or_explicit_origin(tmp_path: Path, url: str, allowed: bool):
    pool = _pool(tmp_path, browser={"api_capture_origins": ["https://api.example.net:8443/"]})
    assert pool._capture_allowed(url, "https://example.org/root") is allowed
    assert capture_origin("http://[::1]/") == ("http", "::1", 80)


@pytest.mark.parametrize("invalid", [
    "https://api.example.org", None, ["https://*.example.org"], ["file:///tmp"], ["https://host:0"],
    ["https://user:secret@host"], ["https://host/path"], ["https://host?q=secret"], ["https://host#tag"],
    ["https://host:65536"], ["https://[::1]bad"], ["https://host:"], [False],
])
def test_reject_invalid_capture_origin_without_echo(tmp_path: Path, invalid):
    path = tmp_path / "project.yaml"
    path.write_text(yaml.safe_dump({
        "project": {"name": "scope", "workspace": "workspace"},
        "source": {"kind": "browser", "seeds": ["https://example.org/"]},
        "browser": {"api_capture_origins": invalid},
    }), encoding="utf8")
    with pytest.raises(ConfigParseError, match="browser.api_capture_origins") as exc:
        load_config(path)
    assert "secret" not in str(exc.value)
    with pytest.raises(ValueError, match="api_capture_origins"):
        _pool(tmp_path, browser={"api_capture_origins": invalid})


def test_cross_origin_readiness_is_not_capture_authority(tmp_path: Path):
    pool = _pool(tmp_path, browser={"readiness": {"response_url": "https://other.example/api*"},
                                    "max_api_capture_bytes": 8})
    pool.egress = meter = _FakeEgress()  # type: ignore[assignment]

    class Unrelated(_FakeResponse):
        @property
        def request(self):
            class Request:
                resource_type = "xhr"

                @property
                def headers(self):
                    pytest.fail("unrelated request headers must not be read")

                @property
                def post_data(self):
                    pytest.fail("unrelated request payload must not be read")

            return Request()

        def body(self):
            pytest.fail("unrelated response must not be read")

    target = "https://example.org/document"
    response = Unrelated("https://other.example/api", method="POST")
    output: list[dict] = []
    signal: list[dict] = []
    response.status = 404
    pool._capture_response(response, output, document_url=target, readiness=signal)
    assert not output and not signal
    response.status = 200
    pool._capture_response(response, output, document_url=target, readiness=signal)
    assert not output and meter.recorded == 0
    assert signal == [{"url": response.url, "status": 200}]
    pool._capture_response(_FakeResponse("https://example.org/items"), output, document_url=target)
    assert len(output) == 1 and output[0]["captured_bytes"] == meter.recorded == 8
    pool.config.raw["browser"]["capture_api_responses"] = False
    pool._capture_response(response, output, document_url=target)
    assert len(output) == 1


def test_unrelated_origin_is_filtered_before_any_headers(tmp_path: Path):
    class Foreign:
        url = "https://foreign.example/path"

        @property
        def headers(self):
            pytest.fail("must not inspect unrelated headers")

        @property
        def request(self):
            pytest.fail("must not inspect unrelated request")

    output: list[dict] = []
    _pool(tmp_path)._capture_response(Foreign(), output, document_url="https://example.org", readiness=[])
    assert output == []


@pytest.mark.parametrize("redirect", [False, True])
def test_render_scopes_initial_and_final_document_evidence(tmp_path: Path, redirect: bool):
    pool = _pool(tmp_path)
    pool.egress = MagicMock(runtime_deadline=None)
    page = MagicMock()
    page.url = "about:blank"
    page.content.return_value = "<html>new</html>"
    request = CrawlRequest("https://example.org/start")

    def navigate(*args, **kwargs):
        on_response = page.on.call_args.args[1]
        on_response(_FakeResponse("https://example.org/initial"))
        page.url = "https://example.org/start"
        on_response(_FakeResponse("https://example.org/before"))
        on_response(_FakeResponse("https://foreign.example/unrelated"))
        if redirect:
            page.url = "https://final.example/end"
            on_response(_FakeResponse("https://final.example/kept"))
        return _FakeResponse(page.url)

    page.goto.side_effect = navigate
    context = MagicMock()
    context.new_page.return_value = page
    result = pool._render(object(), {pool._context_key(request): context}, request)
    expected = ["https://final.example/kept"] if redirect else [
        "https://example.org/initial", "https://example.org/before",
    ]
    assert [x["url"] for x in result.meta["api_responses"]] == expected
    candidates = json.loads(result.headers["x-omnicrawler-api-candidates"])
    assert [x["url"] for x in candidates] == expected
