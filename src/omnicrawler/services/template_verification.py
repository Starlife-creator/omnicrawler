"""Run explicit offline template checks through built-in processors."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .._version import __version__
from ..core.config import AppConfig
from ..core.models import CrawlRequest, FetchResult
from ..templates.evidence import template_binding
from ..templates.verification import VerificationStore, digest, parameters_for


def _read_bounded(path: Path) -> bytes:
    with path.open("rb") as stream:
        value = stream.read(2 * 1024**2 + 1)
    if len(value) > 2 * 1024**2:
        raise ValueError("复验输入文件超过2MiB")
    return value


def _first_fixture_difference(expected: Any, actual: Any) -> dict[str, Any] | None:
    """Bound the diagnostic and avoid re-serializing values into verification history."""
    def compare(want: Any, seen: Any, path: tuple[str | int, ...]) -> dict[str, Any] | None:
        if type(want) is not type(seen):
            return {"path": list(path), "kind": "type", "expected": type(want).__name__,
                    "actual": type(seen).__name__}
        if isinstance(want, dict):
            for key in sorted(want.keys() | seen.keys()):
                node = (*path, key[:120])
                if key not in want or key not in seen:
                    return {"path": list(node), "kind": "unexpected_field" if key not in want else "missing_field"}
                difference = compare(want[key], seen[key], node)
                if difference:
                    return difference
            return None
        if isinstance(want, list):
            for index, (left, right) in enumerate(zip(want, seen, strict=False)):
                difference = compare(left, right, (*path, index))
                if difference:
                    return difference
            if len(want) != len(seen):
                return {"path": list(path), "kind": "length", "expected": len(want), "actual": len(seen)}
            return None
        if want != seen or isinstance(want, float) and str(want) != str(seen):
            return {"path": list(path), "kind": "value"}
        return None

    try:
        return compare(expected, actual, ())
    except RecursionError:
        return {"path": [], "kind": "nesting_limit"}


def verify_fixture(catalog: Any, template_id: str, url: str, fixture: Path, expected: Path,
                   *, values: dict[str, Any] | None = None, store: VerificationStore | None = None) -> dict[str, Any]:
    # Public verification requires a positive sample; empty-only checks must not
    # promote a template in recommendation history.
    return _verify_fixture_case(catalog, template_id, url, fixture, expected, values=values,
                                store=store or VerificationStore(), expectation="positive")


def _verify_fixture_case(catalog: Any, template_id: str, url: str, fixture: Path, expected: Path,
                         *, values: dict[str, Any] | None, store: VerificationStore,
                         expectation: str) -> dict[str, Any]:
    record = catalog.get(template_id)
    if record is None:
        raise KeyError(template_id)
    _require_fixture_url(url)
    payload = _read_bounded(fixture)
    truth = json.loads(_read_bounded(expected).decode("utf8"))
    report = _evaluate_fixture(catalog, record, url, fixture, payload, truth, values=values, expectation=expectation)
    store.record(report)
    return _fixture_outcome(report)


def _require_fixture_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        if parsed.scheme in {"http", "https"} and parsed.hostname and not parsed.username and not parsed.password:
            return
    except ValueError:
        pass
    raise ValueError("固定样本复验需要不含明文凭据的HTTP(S)来源URL；不会访问网络")


def _fixture_outcome(report: dict[str, Any]) -> dict[str, Any]:
    ok = report["status"] == "passed"
    return {"ok": ok, **report,
            "next_action": "retain_as_historical_fixture_evidence" if ok else "review_fields_or_try_generic_template"}


def _evaluate_fixture(catalog: Any, record: Any, url: str, fixture: Path, payload: bytes, truth: Any,
                      *, values: dict[str, Any] | None, expectation: str) -> dict[str, Any]:
    """Compare already-read fixture bytes. Only the explicit verification command records history."""
    if expectation == "confirmed_empty":
        if truth != []:
            raise ValueError("确证空集合样本的真值必须为 []")
    elif expectation != "positive":
        raise ValueError("未知的样本预期")
    elif not isinstance(truth, list) or not truth or len(truth) > 10000 or any(not isinstance(item, dict) for item in truth):
        raise ValueError("固定样本真值必须包含1至10000条原始提取记录")
    parameters = parameters_for(record, url, values)
    raw = catalog.render(record, parameters)
    extraction = raw.get("extract", {})
    if extraction.get("processor") or extraction.get("parser") or extraction.get("extractor") or raw.get("transformers"):
        raise ValueError("固定样本复验只支持内置HTML/JSON处理器，扩展任务需独立验收")
    mode = extraction.get("mode", "html")
    if mode not in {"html", "json"}:
        raise ValueError("固定样本复验只支持HTML/JSON")
    from ..extraction.extractors import HTMLProcessor, JSONProcessor
    config = AppConfig(fixture, fixture.parent, raw, fixture.parent)
    processor = JSONProcessor(config) if mode == "json" else HTMLProcessor(config)
    binding = template_binding(record, parameters)
    report = {**binding, "checked_at": datetime.now(UTC).isoformat(), "verification": "unverified", "verification_kind": "fixture",
              "url_sha256": hashlib.sha256(url.encode()).hexdigest(), "input_sha256": hashlib.sha256(payload).hexdigest(),
              "expected_sha256": digest(truth), "core_version": __version__, "boundary": "builtin_processor_output",
              "network_accessed": False, "status": "error", "diagnostic": "", "valid_for_days": 90}
    try:
        result = processor.process(FetchResult(CrawlRequest(url), url, 200,
                                   {"content-type": "application/json" if mode == "json" else "text/html; charset=utf-8"}, payload, 0))
        actual = [item.data for item in result.records]
        report.update(actual_sha256=digest(actual), expected_records=len(truth), actual_records=len(actual))
        evidence_ok = expectation == "positive" or result.confirmed_empty is True
        report["expectation"] = expectation
        report["status"] = "passed" if evidence_ok and digest(actual) == digest(truth) else "failed"
        report["verification"] = "fixture_verified" if report["status"] == "passed" else "unverified"
        report["diagnostic"] = "" if report["status"] == "passed" else "processor_output_mismatch"
        if not evidence_ok:
            report["diagnostic"] = "processor_did_not_confirm_empty"
        elif report["status"] == "failed":
            report["first_difference"] = _first_fixture_difference(truth, actual) or {"path": [], "kind": "digest"}
    except Exception as exc:
        report["diagnostic"] = type(exc).__name__
    return report
