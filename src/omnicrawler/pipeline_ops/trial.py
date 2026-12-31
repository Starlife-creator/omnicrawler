"""Read-only sample execution policy shared by desktop, CLI and SDK."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..core.utils import atomic_write
from ..quality.delivery_privacy import DeliveryPrivacy, delivery_privacy
from ..templates.capture import config_digest
from .plan_compiler import redact_plan_output

_READ_ACTIONS = {"wait_for", "wait_ms", "wait_for_data", "scroll_bottom", "scroll_until_stable", "scroll"}
_READ_SOURCES = {"file", "static_html", "crawl", "focused", "incremental", "url_list", "rest", "sitemap",
                 "feed", "browser", "media", "sse", "long_poll"}
_SAFE_LABELS = DeliveryPrivacy(enabled=True, kinds=frozenset({"email", "phone", "id_card", "bank_card", "secret_token"}))


def _cap(settings: dict[str, Any], key: str, maximum: int) -> None:
    current = settings.get(key, 0)
    settings[key] = min(current, maximum) if current > 0 else maximum


def trial_config(config: AppConfig, workspace: Path, pages: int) -> AppConfig:
    """Keep input resolution and all deny rules. Replace every output destination."""
    if type(pages) is not int or not 1 <= pages <= 10:
        raise ValueError("试跑页数须为 1 到 10 之间的整数")
    raw = copy.deepcopy(config.raw)
    source, browser, http = raw["source"], raw["browser"], raw["http"]
    if config.source_kind not in _READ_SOURCES or (config.source_kind == "file" and not source.get("local_files")):
        raise ValueError("只读试跑不执行外部程序、插件输入、订阅发送或表单提交。可先导入公开样本。")
    if (str(source.get("method", "GET")).upper() not in {"GET", "HEAD"} or source.get("payload")
            or source.get("login") or raw["auth"].get("provider") or raw["auth"].get("options")
            or source.get("subscribe") or raw["crawl"].get("allow_write_patterns")):
        raise ValueError("只读试跑不能提交数据、登录或使用写操作例外。请提供只读样本。")
    if "plugin_batch" in raw["extract"] or raw.get("transformers") or raw["extract"].get("parser") or raw["extract"].get("extractor"):
        raise ValueError("当前提取规则要求插件执行，无法在只读试跑中安全重现。请使用无插件样本。")
    if source.get("seed_template_overrides"):
        raise ValueError("只读试跑不加载外部网址模板。请先展开模板设置。")
    if config.source_kind == "browser" or browser.get("actions"):
        if (browser.get("engine") != "playwright" or browser.get("launch_args") or browser.get("executable_path")
                or browser.get("persist_profile") or browser.get("provider_id")
                or source.get("headers") or http.get("headers") or raw["session"].get("persist_cookies")
                or any(not isinstance(step, dict) or step.get("action", step.get("type")) not in _READ_ACTIONS
                       for step in browser.get("actions", []))):
            raise ValueError("浏览器试跑仅支持内置 Playwright 的匿名只读等待与滚动。")
    http.update(auto_browser_fallback=False, keep_alive=False, engine="urllib")
    browser.update(selenium_fallback_engine="none", capture_api_responses=False, auto_generate_api_templates=False)
    raw["session"] = {"persist_cookies": False, "bridge_to_http": False, "name": "trial"}
    raw["project"]["workspace"] = str(workspace)
    raw["audit"]["chain_path"] = str(workspace / "logs" / "trial-audit.jsonl")
    raw["storage"] = {"objects": {"backend": "local", "local_directory": "."}, "records": {"backends": []}}
    raw["updates"]["notifications"] = {"enabled": False}
    raw["ai"] = {"mode": "disabled", "providers": {}}
    raw["plugins"].update(paths=[], workspace_paths=[], enabled_market_plugins=[], permission_grants={},
                          approved_permissions=[], hook_options={}, in_process_allowlist=[])
    raw["outputs"] = {"exporter": "default", "privacy": {}, "jsonl": False, "csv": False, "xlsx": False}
    raw["download"] = {"enabled": False, "verified_pdf_manifest": False}
    raw["processors"] = {"pdf": {"enabled": False, "main_records": "none"}}
    raw["regression"]["enabled"] = False
    # A trial can narrow the task's budget, never enlarge it.
    crawl = raw["crawl"]
    if crawl["max_pages"] < 1:
        raise ValueError("任务的页面预算为零，不能发起试跑")
    limit = min(pages, crawl["max_pages"])
    crawl.update(max_pages=limit, concurrency=1)
    _cap(crawl, "max_requests", limit * 3)
    _cap(raw["resources"], "maximum_runtime_seconds", 60)
    _cap(raw["egress"], "maximum_runtime_seconds", 60)
    _cap(raw["egress"], "maximum_requests", 10 + limit * (40 if config.source_kind == "browser" else 4))
    _cap(raw["egress"], "maximum_bytes", 32 * 1024 * 1024)
    _cap(http, "max_response_bytes", 16 * 1024 * 1024)
    _cap(http, "timeout_seconds", 15)
    if config.source_kind in {"sse", "long_poll"}:
        _cap(source, "max_messages", limit)
        _cap(source, "duration_seconds", 15)
    # Prevent a page range from expanding to a huge list before admission.
    pagination = source.get("pagination", {})
    if pagination.get("type") == "page":
        start = int(pagination.get("start", 1))
        step = max(1, int(pagination.get("step", 1)))
        pagination["end"] = min(int(pagination.get("end", start)), start + (limit - 1) * step)
    return AppConfig(config.path, config.root, raw, workspace, trial=True)


def assess_trial(
    config: AppConfig, result: dict[str, Any], samples: list[dict[str, Any]], consistent: bool, *,
    coverage: dict[str, Any] | None = None,
) -> str:
    if result.get("status") != "succeeded":
        return str(result.get("status", "failed"))
    if not consistent or result.get("errors") or result.get("failed"):
        return "incomplete"
    if not result.get("processed") or not samples:
        return "no_observation"
    if not result.get("records"):
        # An absent selector is not evidence of a genuinely empty page. Only an
        # exact set of explicitly reviewed response digests can confirm absence.
        reviewed = config.section("data_quality").get("confirmed_empty_sha256", [])
        digests = [row["content_sha256"] for row in samples]
        if isinstance(reviewed, list) and reviewed and sorted(digests) == sorted(reviewed):
            return "confirmed_empty"
        return "no_match"
    required = {key for key, rule in config.section("extract").get("fields", {}).items()
                if isinstance(rule, dict) and rule.get("required") is True}
    valid = {row["field_name"] for row in result.get("quality", [])
             if row.get("valid") == result["records"] and row.get("present") == result["records"]}
    if coverage:
        kept = coverage["records"]
        if any(row["required"] and (not kept or row["valid"] != kept) for row in coverage["fields"]):
            return "missing_required"
        # Retained rows are authoritative: the pre-dedup quality totals can count
        # more rows than the trial actually kept for delivery.
        return "matched"
    return "missing_required" if required - valid else "matched"


def trial_feedback(config: AppConfig, state: Any, run_id: str) -> dict[str, Any]:
    """Count retained rows, not the first examples or the pre-deduplication quality totals."""
    privacy = delivery_privacy(config)
    rules = config.section("extract").get("fields", {})
    requested = config.section("task").get("requested_fields")
    goals = [key for key in requested if isinstance(key, str)] if isinstance(requested, list) else []
    fields: dict[str, dict[str, Any]] = {}
    for key in dict.fromkeys([*goals, *rules]):
        rule = rules.get(key)
        label = _SAFE_LABELS.sanitize(redact_plan_output(" ".join(key.split())))
        if privacy.sensitive_key(key) or _SAFE_LABELS.sensitive_key(key):
            label = "<redacted>"
        fields[key] = {"name": str(label)[:80], "requested": key in goals,
                       "required": isinstance(rule, dict) and rule.get("required") is True,
                       "present": 0, "nulls": 0, "valid": 0, "unassessed": 0}

    # Keep the cheap, bounded preview for whole-object tasks. For configured
    # fields only, read each kept row once, never retaining its source evidence.
    query = ("SELECT data_json,json_extract(evidence_json,'$._quality.field_checks') FROM records "
             "WHERE run_id=? ORDER BY rowid" if fields else
             "SELECT data_json,NULL FROM records WHERE run_id=? ORDER BY rowid LIMIT 5")
    retained = 0
    preview = []
    for payload, checks_json in state.conn.execute(query, (run_id,)):
        data = json.loads(payload)
        retained += 1
        checks = json.loads(checks_json) if checks_json else {}
        for name, counts in fields.items():
            # A stored null is a present key. Only the original quality contract
            # decides whether it is usable; never test the truthiness of a value.
            present = name in data
            counts["present"] += int(present)
            counts["nulls"] += int(present and data[name] is None)
            check = checks.get(name) if isinstance(checks, dict) else None
            if not isinstance(check, dict) or check.get("presence") not in ("present", "missing"):
                counts["unassessed"] += 1
            elif present and check["presence"] == "present" and check.get("validation_errors") == []:
                counts["valid"] += 1
        if retained <= 5:
            values = _SAFE_LABELS.sanitize(redact_plan_output(privacy.sanitize(data)))
            if isinstance(values, dict):
                preview.append({name[:80]: (str(value)[:240] if isinstance(value, (str, list, dict)) else value)
                                for name, value in list(values.items())[:20]})
    if not fields:
        return {"preview": preview}
    for counts in fields.values():
        counts["missing"] = retained - counts["present"]
    return {"preview": preview, "field_coverage": {"records": retained, "fields": list(fields.values())}}


_CANDIDATE_LIMIT = 16
_CANDIDATE_FORMAT = "trial-comparisons-v1"


def _valid_receipt(row: Any) -> bool:
    counts = ("limit", "responses", "processed", "records")
    digests = ("plan_hash", "report_sha256", "acceptance_sha256")
    return (
        isinstance(row, dict)
        and row.keys() == {*counts, *digests, "source_kind", "run_id", "decision", "historical_reference_only"}
        and row["historical_reference_only"] is True
        and isinstance(row["source_kind"], str) and row["source_kind"] in _READ_SOURCES
        and row["decision"] in ("matched", "confirmed_empty", "incomplete", "no_observation", "no_match",
                                "missing_required", "failed", "partial_success", "cancelled", "timed_out", "paused")
        and isinstance(row["run_id"], str) and re.fullmatch("[0-9a-f]{32}", row["run_id"]) is not None
        and all(isinstance(row[key], str) and re.fullmatch("[0-9a-f]{64}", row[key]) for key in digests)
        and all(type(row[key]) is int and 0 <= row[key] < 2**63 for key in counts)
        and 1 <= row["limit"] <= 10
    )


def record_candidate(config: AppConfig, reference: dict[str, Any], report: bytes, proof: bytes) -> dict[str, Any]:
    """Under the trial lock, remember observations, never reusable proofs or field values."""
    receipt = {
        "historical_reference_only": True, "source_kind": config.source_kind,
        "run_id": reference["run_id"], "decision": reference["decision"], "limit": reference["limit"],
        "plan_hash": reference["plan_hash"], "responses": len(reference["samples"]),
        "processed": reference["summary"]["processed"], "records": reference["summary"]["records"],
        "report_sha256": hashlib.sha256(report).hexdigest(), "acceptance_sha256": hashlib.sha256(proof).hexdigest(),
    }
    if not _valid_receipt(receipt):
        return {"candidate_receipt": None, "candidate_history": None}
    result: dict[str, Any] = {"candidate_receipt": receipt, "candidate_history": None}
    path = config.workspace / "preflight_candidates.json"
    rows = []
    try:
        if path.is_symlink() or (path.exists() and not path.is_file()):
            return result
        if path.exists():
            with path.open("rb") as stream:
                data = stream.read(65537)
            if len(data) > 65536:
                return result
            saved = json.loads(data)
            if (not isinstance(saved, dict) or saved.keys() != {"format", "receipts"}
                    or saved["format"] != _CANDIDATE_FORMAT):
                return result
            rows = saved["receipts"]
            if not isinstance(rows, list) or len(rows) > _CANDIDATE_LIMIT or not all(map(_valid_receipt, rows)):
                return result
        history = {"format": _CANDIDATE_FORMAT, "receipts": [*rows, receipt][-_CANDIDATE_LIMIT:]}
        atomic_write(path, json.dumps(history, indent=2).encode())
        result["candidate_history"] = str(path)
    except (OSError, ValueError, RecursionError):
        # A damaged or unavailable comparison log must not change the trial decision.
        return result
    return result


def require_matching_trial(config: AppConfig, plan_hash: str, *,
                           witnessed: tuple[str, str] | None = None) -> None:
    """Bind the execution to an actual successful observation, never a plan hash alone."""
    try:
        with (config.workspace / "preflight_acceptance.json").open("rb") as handle:
            raw = handle.read(1024 * 1024 + 1)
        if witnessed is not None and (len(raw) > 1024 * 1024 or hashlib.sha256(raw).hexdigest() != witnessed[1]):
            raise ValueError("试跑回执不匹配")
        proof = json.loads(raw)
        if witnessed is not None and proof.get("run_id") != witnessed[0]:
            raise ValueError("试跑记录不匹配")
        if (proof.get("config_sha256") == config_digest(config) and proof.get("plan_hash") == plan_hash
                and proof.get("decision") in {"matched", "confirmed_empty"}
                and proof.get("versions", {}).get("components_consistent") is True
                and proof.get("summary", {}).get("status") == "succeeded" and proof.get("samples")):
            if config.source_kind == "file":
                from ..sources.local_files import declared_files, seed

                inputs = declared_files(config)
                observed = {row["request_fingerprint"]: row["content_sha256"] for row in proof["samples"]}
                paths = {request.fingerprint: inputs[request.url] for request in seed(config)}
                for fp, digest in observed.items():
                    with paths[fp].open("rb") as handle:
                        if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
                            raise ValueError("本地输入已改变")
            sample = proof.get("sample_execution")
            trial_hash = sample.get("plan_hash") if isinstance(sample, dict) else None
            nodes = sample.get("executed_nodes") if isinstance(sample, dict) else None
            if (not isinstance(sample, dict) or sample.get("mode") != "read_only_trial"
                    or sample.get("formal_plan_hash") != plan_hash
                    or not isinstance(trial_hash, str) or len(trial_hash) != 64
                    or not isinstance(nodes, list) or not nodes
                    or any(not isinstance(node, dict) or node.get("plan_hash") != trial_hash
                           or not isinstance(node.get("id"), str) or not node.get("id")
                           or node.get("status") != "succeeded" for node in nodes)):
                raise ValueError("试跑实际执行节点未绑定正式计划")
            return
    except (OSError, AttributeError, ValueError, KeyError, TypeError):
        pass
    raise ValueError("正式运行计划与最近一次试跑计划不一致，或试跑缺少有效结果。请重新试跑。")
