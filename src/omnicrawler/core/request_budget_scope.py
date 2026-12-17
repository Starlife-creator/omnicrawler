"""Opt-in task lifetime for broker request and response-body allowances."""
from __future__ import annotations

from typing import Any, Protocol


class _BudgetConfig(Protocol):
    @property
    def raw(self) -> dict[str, Any]: ...

    @property
    def trial(self) -> bool: ...

    @property
    def source_kind(self) -> str: ...

    def section(self, name: str) -> dict[str, Any]: ...


def task_request_limit(config: _BudgetConfig) -> int | None:
    settings = config.section("egress")
    scope = settings.get("request_budget_scope", "run")
    if scope == "run":
        return None
    if scope != "task":
        raise ValueError("egress.request_budget_scope 必须为 run 或 task")

    task_id, cap = config.section("project").get("task_id"), settings.get("maximum_requests")
    if (not isinstance(task_id, str) or not task_id.strip() or task_id != task_id.strip()
            or type(cap) is not int or cap <= 0):
        raise ValueError("任务级请求额度要求显式 project.task_id 和正整数 egress.maximum_requests")

    source = config.section("source")
    storage = config.section("storage")
    plugs = config.section("plugins")
    extract = config.section("extract")
    output = config.section("outputs")
    http = config.section("http")
    objects = storage.get("objects") or {}
    records = storage.get("records") or {}
    seeds = source.get("seeds")
    notifications = config.section("updates").get("notifications") or {}
    if (config.trial or config.source_kind not in ("rest", "long_poll")
            or http.get("engine") != "urllib" or http.get("auto_browser_fallback") is not False
            or str(source.get("method", "GET")).upper() != "GET" or source.get("payload")
            or not isinstance(seeds, list) or any(not isinstance(seed, str) for seed in seeds)
            or source.get("seed_template_overrides") or source.get("login") or source.get("auth_check")
            or source.get("headers") or http.get("headers") or http.get("render_missing_fields")
            or config.section("auth").get("provider") or config.section("session").get("persist_cookies")
            or plugs.get("paths") != [] or plugs.get("enabled_market_plugins") != []
            or not isinstance(objects, dict) or objects.get("backend", "local") != "local"
            or not isinstance(records, dict) or records.get("backends")
            or config.raw.get("transformers") or config.section("download").get("enabled")
            or not isinstance(notifications, dict) or notifications.get("enabled")
            or config.section("ai").get("enabled") or "plugin_batch" in extract
            or output.get("exporter", "default") != "default" or output.get("plugin_exporters")):
        raise ValueError("任务级请求额度仅支持无登录、无插件、无外部存储的原生 urllib REST/长轮询读取")
    return cap


def task_body_limit(config: _BudgetConfig, request_cap: int | None) -> int | None:
    settings = config.section("egress")
    scope = settings.get("body_budget_scope", "run")
    if scope == "run":
        return None
    if scope != "task":
        raise ValueError("egress.body_budget_scope 必须为 run 或 task")
    cap = settings.get("maximum_bytes")
    if request_cap is None or type(cap) is not int or cap <= 0:
        raise ValueError("任务级响应正文额度要求 egress.request_budget_scope: task 和正整数 egress.maximum_bytes")
    return cap
