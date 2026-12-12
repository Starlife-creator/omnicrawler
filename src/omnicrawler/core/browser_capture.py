"""Origin scope for durable Playwright API evidence, separate from network admission."""
from __future__ import annotations

import re
from ipaddress import IPv6Address
from urllib.parse import urlsplit

Origin = tuple[str, str, int]


def capture_origin(value: object, *, declaration: bool = False) -> Origin | None:
    """Use the browser's serialized HTTP(S) origin, not a domain/suffix or a path pattern."""
    if not isinstance(value, str) or not value or "\\" in value or re.search(r"[\x00-\x20\x7f]", value):
        return None
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
        if not host or url.scheme not in ("http", "https") or url.username is not None:
            return None
        if port == 0 or url.netloc.endswith(":"):
            return None
        if declaration and (url.path not in ("", "/") or "?" in value or "#" in value):
            return None
        if ":" in host:
            if not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", url.netloc):
                return None
            host = IPv6Address(host).compressed
        elif not re.fullmatch(r"[a-z0-9_-]+(?:\.[a-z0-9_-]+)*\.?", host):
            return None
        return url.scheme, host, port or (443 if url.scheme == "https" else 80)
    except ValueError:
        return None


def api_capture_origins(value: object) -> frozenset[Origin]:
    """Reject the entire invalid declaration; never include a possibly secret URL in diagnostics."""
    error = "browser.api_capture_origins 必须是 HTTP(S) 来源列表，仅含协议、主机和可选端口"
    if not isinstance(value, list):
        raise ValueError(error)
    result: set[Origin] = set()
    for item in value:
        origin = capture_origin(item, declaration=True)
        if origin is None:
            raise ValueError(error)
        result.add(origin)
    return frozenset(result)
