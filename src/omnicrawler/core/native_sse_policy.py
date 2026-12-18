"""Opt-in admission for one direct native SSE plaintext-response observation."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from .models import CrawlRequest


_KEY = "sse_response_stream"
_CONTRACT = "native-sse-plaintext-v1"
_MAX_BYTES = 2**63 - 1


class _NativeSsePolicyConfig(Protocol):
    """Read-only task view needed by native SSE admission."""

    @property
    def raw(self) -> Mapping[str, Any]: ...

    @property
    def source_kind(self) -> str: ...

    @property
    def trial(self) -> bool: ...

    def section(self, name: str) -> Mapping[str, Any]: ...


@dataclass(frozen=True, slots=True)
class NativeSseResponsePolicy:
    maximum_bytes: int
    seed: str
    identity: tuple[str, str] | None = None


def _direct_url(url: str) -> bool:
    if not url or any(char.isspace() or ord(char) < 32 for char in url) or any(ch in url for ch in "\\?#"):
        return False
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return False
    return bool(parts.scheme in {"http", "https"} and host and port != 0 and "@" not in parts.netloc)


def native_sse_response_policy(config: _NativeSsePolicyConfig) -> NativeSseResponsePolicy | None:
    source = config.section("source")
    if _KEY not in source:
        return None
    raw = source[_KEY]
    if (not isinstance(raw, dict) or raw.keys() - {"event_identity"} != {"contract", "maximum_bytes"}
            or raw["contract"] != _CONTRACT):
        raise ValueError(f"source.{_KEY} 必须显式使用 {_CONTRACT} 合同及 maximum_bytes")
    maximum = raw["maximum_bytes"]
    if type(maximum) is not int or not 1 <= maximum <= _MAX_BYTES:
        raise ValueError(f"source.{_KEY}.maximum_bytes 必须是 1–{_MAX_BYTES} 的整数")
    http = config.section("http")
    plugins = config.section("plugins")
    storage = config.section("storage")
    objects = storage.get("objects") or {}
    records = storage.get("records") or {}
    notices = config.section("updates").get("notifications") or {}
    output = config.section("outputs")
    seeds = source.get("seeds")
    method = source.get("method", "GET")
    if (
        config.source_kind != "sse" or config.trial or not isinstance(method, str) or method.upper() != "GET"
        or not isinstance(seeds, list) or len(seeds) != 1 or not isinstance(seeds[0], str) or not _direct_url(seeds[0])
        or http.get("engine") != "urllib" or http.get("proxy") or http.get("verify_tls") is not True
        or http.get("auto_browser_fallback") is not False or http.get("respect_robots") is not True
        or any(source.get(key) for key in (
            "payload", "headers", "login", "auth_check", "subscribe", "pagination", "seed_template_overrides",
        ))
        or http.get("headers") or config.section("auth").get("provider")
        or config.section("session").get("persist_cookies")
        or plugins.get("paths") != [] or plugins.get("enabled_market_plugins") != []
        or not isinstance(objects, dict) or objects.get("backend", "local") != "local"
        or not isinstance(records, dict) or records.get("backends")
        or config.raw.get("transformers") or config.section("download").get("enabled")
        or not isinstance(notices, dict) or notices.get("enabled")
        or config.section("ai").get("enabled") or "plugin_batch" in config.section("extract")
        or output.get("exporter", "default") != "default" or output.get("plugin_exporters")
    ):
        raise ValueError(
            f"source.{_KEY} 仅支持单个直接原生 SSE GET、保留 robots、无代理/登录/自定义头/扩展，且仅限本地输出"
        )
    identity = None
    if "event_identity" in raw:
        spec = raw["event_identity"]
        parts = urlsplit(seeds[0])
        task_id = config.section("project").get("task_id")
        if (not isinstance(spec, dict) or spec.keys() != {"contract", "partition", "epoch"}
                or spec["contract"] != "ordered-decimal-v1"
                or not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", v)
                           for v in (spec["partition"], spec["epoch"], task_id))
                or (parts.scheme != "https" and parts.hostname not in {"127.0.0.1", "::1"})
                or output.get("csv") is not True or output.get("jsonl") is not True
                or output.get("verify_jsonl") is not True or output.get("verify_records_csv") is not True
                or output.get("xlsx") or output.get("page_markdown")
                or config.section("download").get("verified_pdf_manifest")
                or config.section("extract").get("mode") != "json"
                or config.section("extract").get("item_path") != "$"):
            raise ValueError("event_identity 需要有序分区、授权代次、任务 ID、HTTPS 或回环、整帧 JSON 和 CSV/JSONL 双回读")
        identity = (spec["partition"], spec["epoch"])
    return NativeSseResponsePolicy(maximum, seeds[0], identity)


def require_native_sse_request(request: CrawlRequest, policy: NativeSseResponsePolicy) -> None:
    if request.url != policy.seed or request.method.upper() != "GET" or request.body is not None or request.headers:
        raise ValueError(f"source.{_KEY} 的实际请求超出声明的直接 SSE 范围")
