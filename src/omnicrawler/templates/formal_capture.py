"""Read-only capture of one sealed REST GET / JSON cursor run. Never grant access."""
from __future__ import annotations

import hashlib
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .._version import __version__
from ..core.config import AppConfig, load_config
from ..core.config_defaults import DEFAULTS
from ..core.config_loader import parse_yaml_mapping
from ..core.utils import json_text
from ..extraction.extractors import decode_body, json_path
from ..pipeline._run import _comparison_scope
from ..pipeline.export_receipts import export_receipts_match
from ..pipeline_ops.plan_compiler import compile_task_plan
from ..pipeline_ops.task_ir import TaskIR
from ..services.column_preview import _checkpoint, _column_snapshot, _validate_path
from ..services.delivery_bundle import _run_receipt
from ..services.delivery_views import load_unique_json
from ..services.page_markdown_delivery import read_archived_source
from ..sources.sources import GenericSource
from .capture import _public_extract, config_digest, formal_cursor_document

_JSON = dict[str, Any]
_MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
_HEX = re.compile(r"[a-f0-9]{64}")
_QUERY_NAMES = {"q", "query", "keyword", "keywords", "search", "region", "country", "year", "limit", "page_size"}
_CRAWL = ("max_pages", "max_depth", "concurrency", "per_domain_concurrency")
_HTTP = ("timeout_seconds", "delay_seconds", "max_response_bytes", "retries")
_QUOTAS = ("maximum_requests", "maximum_bytes", "maximum_concurrency", "maximum_runtime_seconds", "maximum_cost")


class _RejectedError(ValueError):
    """Only non-sensitive explanations may reach command callers."""


def _require(ok: object, reason: str = "缺少同一次完整正式交付的有效回执") -> None:
    if not ok:
        raise _RejectedError(reason)


def _endpoint(seed: str) -> tuple[str, str, int, str]:
    url = urlsplit(seed)
    host = url.hostname
    if (url.scheme not in {"http", "https"} or not host or url.username is not None
            or url.password is not None or url.query or url.fragment or "\\" in seed
            or any(c.isspace() or ord(c) < 32 for c in seed)):
        raise _RejectedError("需要单个无内嵌凭据和查询串的公开 HTTP 接口；业务输入请放在 params")
    port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
    digest = hashlib.sha256(json_text([url.scheme, host, port, url.path]).encode()).hexdigest()
    return url.scheme, host, port, digest


def _literal_inputs(raw: _JSON) -> None:
    text = json_text(raw)
    _require("secret://" not in text and "$" + "{" not in text, "正式方法不接受密钥或环境变量引用")


def load_public_config(path: Path) -> AppConfig:
    """Reject dynamic references before the regular loader can resolve any secret."""
    path = path.expanduser().resolve()
    text = path.read_text(encoding="utf-8")
    _literal_inputs(parse_yaml_mapping(path, yaml_text=text))
    return load_config(path, yaml_text=text)


def check_rebinding(task: _JSON, reference: _JSON, document: _JSON) -> None:
    """CLI receiver must explicitly bind the same endpoint, not broaden the source policy."""
    _literal_inputs(task)
    # Detect stale/edited method contents. This is not a signature or a grant.
    original = {k: v for k, v in reference.items() if k != "method_sha256"}
    metadata = {**document["template"], "acceptance_reference": original}
    digest = hashlib.sha256(json_text({**document, "template": metadata}).encode()).hexdigest()
    _require(digest == reference.get("method_sha256"), "方法内容已变更，请用原正式回执重新另存")
    scheme, host, port, scope = _endpoint(task["source"]["seeds"][0])
    egress = task["egress"]
    _require(scope == reference.get("endpoint_sha256") and egress.get("allowed_domains") == [host]
             and egress.get("allowed_ports") == [port] and egress.get("allowed_schemes") == [scheme]
             and task["crawl"].get("allow_domains") == [host] and task["crawl"].get("same_host") is True,
             "请重新绑定原接口并单独指定准确的授权域名")
    task["project"]["workspace"] = "work/cursor-" + uuid.uuid4().hex


def _project(config: AppConfig) -> tuple[_JSON, _JSON, str]:
    # Reject unsupported semantics rather than silently dropping filters, side effects
    # or privacy policies. Only explicitly typed, bounded positions below can escape.
    allowed = {
        "source": {"kind", "method", "seeds", "params", "pagination"},
        "crawl": {*_CRAWL, "allow_domains"},
        "http": {*_HTTP, "allow_private_network", "auto_browser_fallback"},
        "egress": {*_QUOTAS, "allowed_schemes", "allowed_domains", "allowed_ports"},
        "extract": {"mode", "item_path", "fields"},
        "outputs": {"jsonl", "csv", "xlsx"},
    }
    for section, value in config.raw.items():
        if section == "project":
            _require(not set(value) - {"name", "root", "workspace", "task_id"}
                     and all(isinstance(item, str) for item in value.values()), "仅支持基本项目字段")
            continue
        _require(section in DEFAULTS, "不能另存未知配置块")
        defaults = DEFAULTS[section]
        if section in allowed:
            for key, entry in value.items():
                _require(key in allowed[section] or (key in defaults and json_text(defaults[key]) == json_text(entry)),
                         "任务含正式另存尚不支持的选项，请保留原配置")
        else:
            _require(json_text(defaults) == json_text(value), "任务含额外扩展、会话或副作用，未另存")
    source, extract = config.section("source"), config.section("extract")
    crawl, http, egress = config.section("crawl"), config.section("http"), config.section("egress")
    outputs = config.section("outputs")
    seeds, pagination = source["seeds"], source.get("pagination", {})
    _require(not config.trial and source["kind"] == "rest" and source.get("method", "GET") == "GET"
             and extract["mode"] == "json" and len(seeds) == 1 and isinstance(seeds[0], str)
             and set(pagination) == {"type", "next_path", "parameter"} and pagination["type"] == "cursor"
             and pagination["parameter"] in {"cursor", "after", "page_cursor", "next_cursor"},
             "首版只支持单接口内置 REST GET/JSON 参数游标")
    scheme, host, port, scope = _endpoint(seeds[0])
    _require(crawl["allow_domains"] == [host] and egress["allowed_domains"] == [host]
             and scheme in egress["allowed_schemes"] and egress["allowed_ports"] in ([], [port]),
             "原任务须在 crawl 与 egress 明确绑定同一单域，不能扩大访问范围")
    _require(all(type(crawl[key]) is int and crawl[key] >= 0 for key in _CRAWL)
             and crawl["max_pages"] > 0 and crawl["concurrency"] > 0
             and all(type(value) in (int, float) and value >= 0
                     for value in [*(http[k] for k in _HTTP), *(egress[k] for k in _QUOTAS)])
             and all(type(outputs[k]) is bool for k in ("jsonl", "csv", "xlsx")) and outputs["jsonl"],
             "需要有效预算和 JSONL 正式交付")
    declarations: _JSON = {key: {"type": "string", "required": True} for key in ("seed_url_1", "approved_domain")}
    params = {}
    for key, value in source.get("params", {}).items():
        _require(key in _QUERY_NAMES and type(value) in (str, int) and str(value).strip(), "不支持的查询参数")
        declarations["param_" + key] = {"type": "integer" if type(value) is int else "string", "required": True}
        params[key] = "{{param_" + key + "}}"
    projection = _public_extract(extract)
    item_path = projection["item_path"]
    _require(item_path.endswith("[*]") and 0 < len(projection["fields"]) <= 128, "需要明确的列表和字段路径")
    _validate_path(item_path[:-3])
    _validate_path(pagination["next_path"])
    for name, rule in projection["fields"].items():
        _require(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", name) and "path" in rule
                 and not set(rule) - {"path", "required"} and type(rule.get("required", False)) is bool,
                 "仅支持普通单值 JSON 字段")
        _validate_path(name)
        _validate_path(rule["path"])
    task = {
        "project": {"name": "reused_cursor", "root": ".", "workspace": "work/cursor-" + uuid.uuid4().hex},
        "source": {"kind": "rest", "method": "GET", "seeds": ["{{seed_url_1}}"], "params": params,
                   "pagination": {"type": "cursor", "next_path": pagination["next_path"],
                                  "parameter": pagination["parameter"]}},
        "crawl": {"same_host": True, "allow_domains": ["{{approved_domain}}"], **{k: crawl[k] for k in _CRAWL}},
        "http": {"respect_robots": True, "auto_browser_fallback": False, **{k: http[k] for k in _HTTP}},
        "egress": {"enabled": True, "audit": True, "allowed_domains": ["{{approved_domain}}"],
                   "allowed_schemes": [scheme], "allowed_ports": [port], **{k: egress[k] for k in _QUOTAS}},
        "extract": projection, "outputs": {k: outputs[k] for k in ("jsonl", "csv", "xlsx")},
        "plugins": {"paths": [], "enabled_market_plugins": []},
    }
    return task, declarations, scope


def _summary(db: sqlite3.Connection, config: AppConfig, run_id: str, plan_hash: str) -> _JSON:
    task_id = config.section("project").get("task_id")
    task_key = "id:" + task_id if task_id else "legacy:" + config.project_name
    row = db.execute(
        "SELECT r.summary_json, e.details_json FROM runs r JOIN run_identities i USING(run_id) "
        "JOIN run_state_events e USING(run_id) WHERE r.run_id=? AND r.config_path=? AND i.task_key=? "
        "AND r.status='succeeded' AND r.finished_at IS NOT NULL AND e.reason='finish' AND e.to_state='succeeded'",
        (run_id, str(config.path), task_key),
    ).fetchone()
    _require(row and _run_receipt("succeeded", run_id, row[0])["coverage"] != "partial")
    summary = load_unique_json(row[0])
    _require(summary == load_unique_json(row[1]) and summary["run_id"] == run_id and summary["status"] == "succeeded")
    setup = _checkpoint(db, run_id, "setup", "setup")
    _require(setup.get("cursor_method") == {"format": 1, "core": __version__, "plan_hash": plan_hash}
             and setup["config_sha256"] == config_digest(config) and setup["comparison_scope"] == _comparison_scope(config)
             and setup["resume"] is False and setup["retry_failed"] is False,
             "运行缺少实际内置生产者或与当前计划不符；旧回执不能替代新运行")
    pages, records = summary["processed"], summary["records"]
    limit = config.section("crawl")["max_pages"]
    crawl = _checkpoint(db, run_id, "crawl", "crawl")
    coverage = summary["coverage"]
    _require(type(pages) is int and 2 <= pages < limit and type(records) is int and records >= pages
             and summary["responses"] == pages and summary["errors"] == 0 and summary["pdf"] is None
             and crawl["effective_max_pages"] == limit and crawl["page_limit_reached"] is False
             and crawl["processed"] == pages and coverage["run_id"] == run_id
             and coverage["observed_traversal"] == "observed_paths_exhausted"
             and coverage["discovery_steps"] == pages and not coverage["truncated"]
             and not any(coverage[k] for k in ("known_discovery_gaps", "failed_discovery_steps",
                                               "unrecorded_discovery_steps", "workspace_unfinished_requests")),
             "需要至少两页且已完整结束的游标链，不能截断或覆盖预算")
    plugins = summary["plugins"]
    _require(not plugins["hooks"] and not plugins["transformers"] and not plugins["task_plugins"]
             and all(p.startswith("builtin-site-adapters@") for p in plugins["plugins"]),
             "本次运行包含未支持的扩展处理者")
    return summary


def _check_pages(db: sqlite3.Connection, config: AppConfig, run_id: str, summary: _JSON) -> None:
    # Replay only the built-in continuation rule over bounded, hash-checked local archives.
    # A missing next field must not be mistaken for an explicit terminal null.
    source = GenericSource(config)
    request, = source.seed()
    pages = summary["processed"]
    root = config.workspace.resolve()
    observed = 0
    seen_pages = 0
    rows = db.execute("SELECT * FROM responses WHERE run_id=? ORDER BY id", (run_id,))
    for n, row in enumerate(rows, 1):
        seen_pages = n
        fp = request.fingerprint
        _require(n <= pages and row["request_fingerprint"] == fp and row["status_code"] == 200
                 and row["url"] == row["final_url"] == request.url and row["content_type"] == "application/json")
        fetch, extract, discover = (_checkpoint(db, run_id, stage, "step:" + fp)
                                    for stage in ("fetch", "extract", "discover"))
        _require(fetch.get("builtin_http_get") is True and fetch["http_status"] == 200
                 and fetch["response_bytes"] == row["size_bytes"] and extract.get("builtin_json") is True
                 and extract["parent_id"] == discover["parent_id"] == "fetch:" + fp
                 and type(extract["records"]) is int and extract["records"] > 0,
                 "缺少实际内置 HTTP GET 或 JSON 提取回执")
        archived, _ = read_archived_source(root / "raw", root, dict(row),
                                           min(_MAX_ARCHIVE_BYTES, config.section("http")["max_response_bytes"]),
                                           label="JSON", suffixes={".json"})
        archived.request = request
        data = load_unique_json(decode_body(archived))
        values = json_path(data, config.section("source")["pagination"]["next_path"])
        _require(len(values) == 1, "来源缺少明确的游标结束标记")
        children = source._discover_api_next(archived)
        more = int(n < pages)
        diagnostic = archived.meta["pagination_diagnostic"]
        _require(len(children) == more and discover["pages_seen"] == n
                 and discover["discovered"] == discover["enqueued"] == more
                 and discover["rejected"] == discover["duplicates"] == 0
                 and all(discover.get(k) == v for k, v in diagnostic.items())
                 and discover["stop_reason"] == ("next_request_generated" if more else "no_next_value"),
                 "游标链不完整，未生成方法")
        if more:
            request = children[0]
        observed += extract["records"]
    count = db.execute("SELECT count(*) FROM records WHERE run_id=? AND record_type='json_item'", (run_id,)).fetchone()[0]
    _require(seen_pages == pages and observed == summary["records"] == count and not db.execute(
        "SELECT 1 FROM records r JOIN record_edits e USING(record_id) WHERE r.run_id=? "
        "UNION ALL SELECT 1 FROM column_revisions WHERE run_id=? LIMIT 1", (run_id, run_id),
    ).fetchone(), "原始记录已变更或数量不符")


def _check_delivery(db: sqlite3.Connection, config: AppConfig, run_id: str, summary: _JSON) -> str:
    key = f"{run_id}:export:default"
    commit = db.execute(
        "SELECT c.result_json FROM export_commits c JOIN runs r USING(run_id) "
        "WHERE c.run_id=? AND c.idempotency_key=? AND c.exporter='default' AND c.status='succeeded' "
        "AND c.updated_at<=r.finished_at", (run_id, key),
    ).fetchone()
    _require(commit)
    result = load_unique_json(commit[0])
    _require(result["run_id"] == run_id and result["records"] == summary["records"]
             and result["responses"] == summary["processed"] and not result["warnings"] and not result["errors"]
             and not result.get("column_path_overrides") and {**result, "plugin_exporters": {}} == summary["export"])
    facts = result["delivery"]
    _require(facts["budget_exhausted"] is False and facts["pagination_gap_suspected"] is False
             and facts["frontier_pending"] == 0 and facts["pages_visited"] == summary["processed"]
             and facts["effective_max_pages"] == config.section("crawl")["max_pages"]
             and facts["records_delivered"] == summary["records"])
    proof = _checkpoint(db, run_id, "export_input", key)
    files = result["files"]
    expected = {"summary": "summary.json", "jsonl": "records.jsonl", "csv": "records.csv", "xlsx": "extraction_results.xlsx"}
    output = config.workspace.resolve() / "output"
    _require(_HEX.fullmatch(proof["fingerprint"]) and output.resolve() == output
             and all(files.get(k) == str(output / name) for k, name in expected.items()
                     if k == "summary" or config.section("outputs")[k])
             and len(files) == len(proof["output_receipts"])
             and export_receipts_match(config.workspace, result, proof["output_receipts"]),
             "原始交付已被替换、缺失或不完整")
    saved = load_unique_json((output / "summary.json").read_bytes())
    _require({**saved, "files": {**saved["files"], "summary": files["summary"]}} == result)
    return hashlib.sha256(json_text([run_id, proof["output_receipts"]]).encode()).hexdigest()


def prepare_formal(config: AppConfig, run_id: str, output: Path, *, template_id: str) -> tuple[bytes, list[str]]:
    """Do not open StateStore, migrate, create locks, retry, or refresh delivery files."""
    output = output.expanduser()
    _require(not output.is_symlink() and not output.exists() and output.suffix.lower() in {".yaml", ".yml"}
             and not output.resolve().is_relative_to(config.workspace.resolve()), "请选择原工作区以外的新 YAML 文件")
    output = output.resolve()
    _require(re.fullmatch(r"[a-f0-9]{32}", run_id), "请指定正式运行 ID")
    try:
        task, declarations, scope = _project(config)
        plan = compile_task_plan(TaskIR.from_config(config.raw))
        with _column_snapshot(config) as db:
            summary = _summary(db, config, run_id, plan.plan_hash)
            _check_pages(db, config, run_id, summary)
            receipt = _check_delivery(db, config, run_id, summary)
        reference = {"kind": "formal_rest_cursor_v1", "historical_reference_only": True,
                     "plan_hash": plan.plan_hash, "endpoint_sha256": scope, "core": __version__,
                     "delivery_sha256": receipt,
                     "processed": summary["processed"], "records": summary["records"]}
        payload = formal_cursor_document(output, template_id, task, declarations, reference)
    except _RejectedError:
        raise
    except (ValueError, KeyError, AttributeError, TypeError, OverflowError, RecursionError, OSError, sqlite3.Error):
        raise ValueError("无法核对原任务、归档和正式交付；未生成方法") from None
    return payload, list(declarations)
