"""Network diagnosis must never probe, auto-allow, or equate policy refusal with an HTTP reply."""
from __future__ import annotations

import json
import socket
import urllib.error
from pathlib import Path
from unittest.mock import patch

import pytest

from omnicrawler.commands.run_status import execute
from omnicrawler.core.config import load_config
from omnicrawler.core.errors import PermanentFetchError, PolicyBlockedError
from omnicrawler.core.models import CrawlRequest
from omnicrawler.quality.diagnostic_experience import diagnose as explain
from omnicrawler.quality.diagnostics import DiagnosticRecorder, ErrorCategory, diagnose, diagnose_from_state
from omnicrawler.quality.error_center import build_error_center, diagnose_error
from omnicrawler.security.egress import EgressBroker
from omnicrawler.security.policy import NetworkTargetPolicy
from omnicrawler.state import StateStore


@pytest.mark.parametrize(("detail", "outcome", "recoverable"), [
    ("[Errno -3] Temporary failure in name resolution", "dns_temporary", True),
    ("[WinError 11002] getaddrinfo failed", "dns_temporary", True),
    ("[Errno -2] Name or service not known", "dns_unresolved", False),
    ("[Errno 11001] getaddrinfo failed", "dns_unresolved", False),
])
def test_cross_platform_saved_dns_signatures(detail, outcome, recoverable):
    message = f"DNS解析失败，已按安全策略阻止访问: private.example: {detail}"
    report = diagnose(f"policy: PermissionError: {message}")
    assert report.network == {"outcome": outcome, "http_exchange": "not_sent_for_this_check"}
    assert "未发出 HTTP" in report.cause and report.retryable is recoverable
    assert "private.example" not in json.dumps(report.to_dict(), ensure_ascii=False)
    assert report.auto_fix is None
    diagnosis = diagnose_error("policy", "PermissionError", message, False)
    assert diagnosis.network == report.network and diagnosis.fix is None
    assert diagnosis.retryable is recoverable


def test_live_exception_uses_cause_and_status_instead_of_incidental_text():
    try:
        raise PolicyBlockedError("opaque") from socket.gaierror(socket.EAI_AGAIN, "localized")
    except PolicyBlockedError as exc:
        assert diagnose(exc).network["outcome"] == "dns_temporary"
    direct = urllib.error.HTTPError("https://site.example/", 404, "reason", {}, None)
    assert diagnose(direct).network["http_status"] == 404
    error = PermanentFetchError("HTTP 401: ignored")
    error.http_status = 502
    assert diagnose(error).network == {
        "outcome": "http_error", "http_exchange": "response_received", "http_status": 502,
    }
    error.http_status = 0
    assert diagnose(error).network is None


@pytest.mark.parametrize(("message", "expected", "status"), [
    ("HTTP 404: https://private.example/503?sig=do-not-print", "network_permanent", 404),
    ("HTTP 429: https://private.example/", "rate_limited", 429),
    ("HTTP 503: https://private.example/", "network_transient", 503),
    ("Browser main document: HTTP 403", "access_policy", 403),
])
def test_http_error_reports_actual_response_only(message, expected, status):
    report = diagnose_error("fetch", "PermanentFetchError", message)
    assert report.category == expected and report.fix is None
    assert report.network == {"outcome": "http_error", "http_exchange": "response_received", "http_status": status}
    assert f"已收到 HTTP {status}" in report.explanation
    rendered = json.dumps(report.to_dict(), ensure_ascii=False)
    assert "private.example" not in rendered and "do-not-print" not in rendered


@pytest.mark.parametrize("message", [
    "extract: ValueError: missing DNS column",
    "extract: ValueError: DNS data source report",
    "extract: ValueError: https://example.test/?kind=DNS",
    "policy: PermissionError: robots.txt不允许抓取此地址，或robots检查失败且配置为fail-closed",
    "fetch: PermanentFetchError: Browser main document: HTTP 0",
    "fetch: PermanentFetchError: HTTP 304: https://example.test",
    "policy: PermissionError: 重定向目标被拦截: 域名解析到内网或保留地址: 198.18.0.1",
])
def test_business_text_and_unproved_network_outcomes_are_not_reclassified(message):
    report = diagnose(message)
    assert report.network is None and "network" not in report.to_dict()
    assert report.category is ErrorCategory.UNKNOWN


def test_literal_target_is_not_mislabelled_as_a_dns_or_login_failure():
    reason = "默认禁止访问本机、内网或保留地址"
    report = diagnose_error("policy", "PermissionError", reason, retryable=True)
    assert report.network["outcome"] == "address_blocked"
    assert not report.retryable and report.fix is None
    assert explain(reason).category == "access_policy"
    assert "network" not in diagnose_error("fetch", "TimeoutError", "timed out").to_dict()


def test_policy_to_saved_run_and_status_no_extra_lookup_or_http(tmp_path: Path):
    task = tmp_path / "t.yaml"
    task.write_text(
        "project: {name: demo, workspace: work}\n"
        "source: {kind: static_html, seeds: ['https://notice.example/']}\n",
        encoding="utf8",
    )
    config = load_config(task)
    request = CrawlRequest("https://notice.example/secret?sig=must-not-leak")
    answers = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.2", 443))]
    with patch("socket.getaddrinfo", side_effect=[socket.gaierror(socket.EAI_AGAIN, "temporary"), answers]) as dns:
        with patch("socket.create_connection", side_effect=AssertionError("unexpected connection")):
            with StateStore(config.workspace / "state.sqlite3") as state:
                run = state.start_run("demo", str(task))
                recorder = DiagnosticRecorder(config.workspace)
                policy = NetworkTargetPolicy(config)
                accepted, reason = policy.allowed(request.url)
                assert not accepted
                blocked = PermissionError(reason)
                state.add_error(run, request, "policy", blocked, retryable=False)
                with pytest.raises(PolicyBlockedError) as denied:
                    EgressBroker(config).authorize(request.url, purpose="fetch")
                state.add_error(run, request, "policy", denied.value, retryable=False)
                incident = recorder.failure(run, "policy", denied.value, request=request)
                data = json.loads(incident.read_text(encoding="utf8"))
                assert data["network"] == {"outcome": "dns_address_blocked", "http_exchange": "not_sent_for_this_check"}
                assert "must-not-leak" not in json.dumps(data)
                state.add_error(run, request, "fetch", PermanentFetchError(f"HTTP 503: {request.url}"), retryable=False)
                state.finish_run(run, "failed", {})
                reports = diagnose_from_state(run, state)
                center = build_error_center(state, tmp_path / "out", run)
            status = execute(str(task))["diagnostics"]
            assert dns.call_count == 2
    assert [x["network"] for x in status] == [r.network for r in reports]
    assert [x["network"]["outcome"] for x in status] == ["http_error", "dns_address_blocked", "dns_temporary"]
    assert {row["diagnosis"]["network"]["outcome"] for row in center["groups"]} == {
        "http_error", "dns_address_blocked", "dns_temporary",
    }
    assert all(row["diagnosis"]["fix"] is None for row in center["groups"])
    html = Path(center["files"]["html"]).read_text(encoding="utf8")
    assert "未发出 HTTP" in html and "已收到 HTTP 503" in html
    assert "must-not-leak" not in html and "notice.example" not in html
    assert "notice.example" not in json.dumps(status, ensure_ascii=False)
