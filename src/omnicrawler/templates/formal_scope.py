"""Validate a formal receiver endpoint without importing capture or execution."""
from __future__ import annotations

import hashlib
from typing import Any
from urllib.parse import urlsplit

from ..core.utils import json_text

_JSON = dict[str, Any]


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


def check_scope(task: _JSON, reference: _JSON) -> None:
    """Shared endpoint check, including the actual saved sample/worker input."""
    source = task["source"]
    _require(source.get("kind") == "rest" and source.get("method", "GET") == "GET"
             and isinstance(source.get("seeds"), list) and len(source["seeds"]) == 1
             and isinstance(source["seeds"][0], str) and task["egress"].get("enabled") is True,
             "请重新绑定单个原始接口")
    scheme, host, port, scope = _endpoint(source["seeds"][0])
    egress = task["egress"]
    _require(scope == reference.get("endpoint_sha256") and egress.get("allowed_domains") == [host]
             and egress.get("allowed_ports") == [port] and egress.get("allowed_schemes") == [scheme]
             and task["crawl"].get("allow_domains") == [host] and task["crawl"].get("same_host") is True,
             "请重新绑定原接口并单独指定准确的授权域名")
