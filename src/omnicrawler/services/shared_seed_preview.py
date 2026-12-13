"""Plan-only comparison of anonymous HTTPS seed slots; never an egress token."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..core.config import AppConfig, load_config
from ..pipeline_ops.plan_compiler import compile_task_plan
from ..pipeline_ops.task_ir import TaskIR

_CONFIG_LIMIT = 1024 * 1024
_MAX_SEEDS = 256
_REPRESENTATION_HEADERS = {"accept", "accept-language", "user-agent"}
_DNS_NAME = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}")


def _read_task(path: Path) -> AppConfig:
    with path.open("rb") as stream:
        data = stream.read(_CONFIG_LIMIT + 1)
    if len(data) > _CONFIG_LIMIT:
        raise ValueError("任务配置超过共享预估的 1 MiB 限额")
    return load_config(path, yaml_text=data.decode("utf-8"))


def _seed_is_candidate(url: str, egress: dict[str, Any]) -> bool:
    if len(url) > 2048 or not url.isascii() or any(char.isspace() or ord(char) < 32 for char in url):
        return False
    # Exact seed strings; do not normalize query parameters, identify accounts or resolve DNS.
    if "?" in url or "#" in url or "\\" in url:
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (
            parts.scheme == "https" and parts.port in (None, 443)
            and parts.username is None and parts.password is None
            and _DNS_NAME.fullmatch(host) is not None and not host.endswith((".local", ".localhost", ".internal"))
            and host in {str(domain).casefold() for domain in egress.get("allowed_domains", ())}
            and "https" in egress.get("allowed_schemes", ())
            and (not egress.get("allowed_ports") or 443 in egress["allowed_ports"])
        )
    except ValueError:
        return False


def _route(config: AppConfig) -> tuple[list[str], str, str]:
    source, http = config.section("source"), config.section("http")
    egress, auth = config.section("egress"), config.section("auth")
    crawl, plugins = config.section("crawl"), config.section("plugins")
    browser, session = config.section("browser"), config.section("session")
    seeds = source.get("seeds", [])
    if (config.source_kind != "rest" or not isinstance(seeds, list) or not 1 <= len(seeds) <= _MAX_SEEDS
            or any(not isinstance(seed, str) for seed in seeds) or len(set(seeds)) != len(seeds)
            or str(source.get("method", "GET")).upper() != "GET"
            or any(source.get(key) for key in ("payload", "headers", "auth_check", "login", "pagination",
                                               "seed_template_overrides", "subscribe", "render"))):
        return [], "", "not_plain_rest_seed_list"
    headers = http.get("headers", {})
    if (not isinstance(headers, dict) or any(str(k).casefold() not in _REPRESENTATION_HEADERS for k in headers)
            or auth.get("provider") or auth.get("options") or auth.get("url") or session.get("persist_cookies")
            or http.get("proxy") or http.get("allow_private_network") or egress.get("credential_domains")):
        return [], "", "state_or_identity_not_known"
    if (http.get("engine") != "urllib" or http.get("auto_browser_fallback") or browser.get("actions")
            or not all(http.get(key) is True for key in ("verify_tls", "respect_robots", "robots_fail_closed",
                                                         "resolve_dns", "dns_fail_closed"))
            or http.get("tls_insecure_domains") or egress.get("enabled") is not True
            or crawl.get("allow_write_patterns") or config.section("updates").get("enabled")
            or plugins.get("paths") != [] or plugins.get("workspace_paths")
            or plugins.get("enabled_market_plugins") != []):
        return [], "", "runtime_route_not_plain"
    if (crawl["max_pages"] < len(seeds)
            or any(0 < n < len(seeds) for n in (crawl.get("max_requests", 0), egress.get("maximum_requests", 0)))):
        return [], "", "declared_budget_below_seed_count"
    if not all(_seed_is_candidate(seed, egress) for seed in seeds):
        return [], "", "seed_requires_independent_review"
    if compile_task_plan(TaskIR.from_config(config.raw)).conflicts:
        return [], "", "plan_conflicts"

    # Only exact agreement on stated transport/routing inputs creates an opportunity.
    # No digest, URL, setting value or credential leaves this operation.
    route = {"source": {key: value for key, value in source.items() if key != "seeds"},
             "http": http, "egress": egress, "session": session, "crawl": crawl,
             "browser": browser, "resources": config.section("resources")}
    return seeds, json.dumps(route, sort_keys=True, ensure_ascii=False), ""


def preview_shared_seeds(paths: list[Path]) -> dict[str, Any]:
    if not 2 <= len(paths) <= 10:
        raise ValueError("共享预估需要明确指定 2 到 10 个任务配置")
    configs = [_read_task(path) for path in paths]
    if len({config.path for config in configs}) != len(configs):
        raise ValueError("同一个配置不能重复参加共享预估")
    if len({config.workspace.resolve() for config in configs}) != len(configs):
        raise ValueError("任务必须有各自独立的工作区；共享预估不会合并工作区")
    counters: Counter[tuple[str, str]] = Counter()
    tasks = []
    for index, config in enumerate(configs, start=1):
        seeds, route, excluded = _route(config)
        if not excluded:
            counters.update((route, seed) for seed in seeds)
        tasks.append({"slot": index, "status": "separate" if excluded else "candidate",
                      "eligible_seed_slots": len(seeds), "reason": excluded or "provisional_only"})
    return {
        "kind": "anonymous_seed_share_preview", "tasks": tasks,
        "logical_seed_slots": counters.total(), "provisional_distinct_groups": len(counters),
        "provisional_shared_groups": sum(count > 1 for count in counters.values()),
        "network_requests": 0, "execution_authorized": False,
        "note": "只预估已声明种子，不判定站点可达、运行权限或减少的实际请求。"
                "执行前仍须逐任务核验范围、robots、预算、会话、终址和响应是否可共享。",
    }
