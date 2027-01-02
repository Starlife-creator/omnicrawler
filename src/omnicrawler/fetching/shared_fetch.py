"""Cross-task single-flight cache for explicitly opted-in anonymous public GETs.

Sharing is intentionally narrow: only identical, credential-free representation GETs
in one configured local directory and compartment. The per-key OS file lock is the
physical-request lease: the kernel releases it when a holder process exits, so a
waiting task can take over after a crash without a second fetch while a live holder
is still working. Subscribers keep their own state, records, cancellation and output.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections.abc import Callable
from datetime import UTC
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from ..core.errors import TaskStoppedError
from ..core.file_lock import FileLockBusyError, file_lock
from ..core.utils import atomic_write

_LOCAL_GUARD = threading.Lock()
_LOCAL_LOCKS: dict[str, threading.Lock] = {}
_SENSITIVE_HEADER = re.compile(
    r"(?:authorization|cookie|proxy-authorization|x-api-key|api-key|access[_-]?token|secret|session)",
    re.IGNORECASE,
)
_REPRESENTATION_CACHE_HEADERS = ("content-type", "content-encoding", "content-language", "vary")


def _local_lock(path: Path) -> threading.Lock:
    with _LOCAL_GUARD:
        return _LOCAL_LOCKS.setdefault(str(path), threading.Lock())


def _http_scope(config: Any) -> dict[str, Any]:
    """Stable authorization + representation settings (not per-task budgets)."""
    http = config.section("http")
    egress = config.section("egress")
    crawl = config.section("crawl")
    return {
        "http": http,
        "authorization": {
            "egress": {key: egress.get(key) for key in (
                "enabled", "allowed_schemes", "allowed_ports", "allowed_domains",
                "credential_domains", "credential_purposes",
            )},
            "crawl": {key: crawl.get(key) for key in (
                "same_host", "allow_domains", "deny_patterns", "allow_patterns", "focus_keywords",
            )},
            "session": config.section("session"),
            "auth": config.section("auth"),
            "source_kind": getattr(config, "source_kind", None),
            "source_method": config.section("source").get("method", "GET"),
        },
    }


def shared_fetch_key(request: Any, config: Any, *, engine: str) -> str | None:
    """Return the physical-fetch key or None when this request is not safely shareable."""
    section = config.section("shared_fetch")
    if not section.get("enabled"):
        return None
    if engine != "http" or config.trial:
        return None
    if request.method.upper() != "GET" or request.body not in (None, b"", ""):
        return None
    if request.render or request.kind != "page":
        return None
    http = config.section("http")
    if str(http.get("engine", "urllib")).lower() != "urllib" or http.get("proxy"):
        return None
    auth = config.section("auth")
    if auth.get("provider") or auth.get("options") or auth.get("url"):
        return None
    source = config.section("source")
    if source.get("login") or source.get("auth_check") or source.get("seed_template_overrides") \
            or source.get("subscribe") or source.get("pagination"):
        return None
    if config.section("session").get("persist_cookies"):
        return None
    if config.section("updates").get("enabled"):
        return None
    # The frontier redacts credential headers before a request is claimed. Rebuild the
    # effective representation from the configuration layers the fetcher will use, not
    # only from the possibly-redacted request.headers.
    effective: dict[str, str] = {}
    for layer in (http.get("headers"), source.get("headers"), request.headers):
        if isinstance(layer, dict):
            for key, value in layer.items():
                effective[str(key).lower()] = str(value)
    headers = sorted(effective.items())
    if any(_SENSITIVE_HEADER.search(key) for key, _ in headers):
        return None
    if any(key in {"if-none-match", "if-modified-since", "if-match", "if-unmodified-since"}
           for key, _ in headers):
        return None
    packed = {
        "version": 1,
        "compartment": str(section.get("compartment") or ""),
        "method": request.method.upper(),
        "url": request.url,
        "headers": headers,
        "body_sha256": hashlib.sha256(request.body or b"").hexdigest() if isinstance(request.body, bytes)
        else hashlib.sha256(str(request.body or "").encode("utf-8")).hexdigest(),
        "kind": request.kind,
        "render": bool(request.render),
        "route": _http_scope(config),
    }
    encoded = json.dumps(packed, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _directory(config: Any) -> tuple[Path, float]:
    section = config.section("shared_fetch")
    raw = str(section.get("dir") or "").strip()
    if not raw:
        raise ValueError("shared_fetch.enabled 需要明确的共享目录 shared_fetch.dir")
    directory = config.resolve(raw)
    try:
        ttl = float(section.get("ttl_seconds", 300.0))
    except (TypeError, ValueError):
        ttl = 300.0
    return directory, max(0.0, ttl)


def _paths(directory: Path, key: str) -> tuple[Path, Path]:
    base = directory / "objects" / key[:2]
    return base / f"{key}.json", base / f"{key}.body"


def _cache_control(headers: dict[str, str]) -> dict[str, str | bool] | None:
    """Parse Cache-Control directives; None means malformed and therefore unshareable."""
    raw = headers.get("cache-control", "")
    directives: dict[str, str | bool] = {}
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        name, sep, value = item.partition("=")
        name = name.strip().lower()
        if not name:
            return None
        if sep:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == "\"":
                value = value[1:-1]
            directives[name] = value
        else:
            directives[name] = True
    return directives


def _freshness_seconds(headers: dict[str, str], now: float | None = None) -> tuple[bool, float | None]:
    """Return (shareable, response freshness lifetime). Zero or negative means already stale."""
    directives = _cache_control(headers)
    if directives is None:
        return False, None
    if any(name in directives for name in ("no-store", "private", "no-cache")):
        return False, None
    vary = headers.get("vary", "")
    if any(part.strip() == "*" for part in vary.split(",")):
        return False, None
    if "cache-control" not in headers and "no-cache" in headers.get("pragma", "").lower():
        return False, None
    age = 0.0
    if "age" in headers:
        try:
            age = float(headers["age"])
        except ValueError:
            return False, None
        if not (age >= 0.0 and age < float("inf")):
            return False, None
    lifetime: float | None = None
    for name in ("s-maxage", "max-age"):
        if name not in directives:
            continue
        value = directives[name]
        if value is True:
            return False, None
        try:
            lifetime = float(str(value))
        except ValueError:
            return False, None
        break
    if lifetime is not None:
        if not (lifetime > 0.0 and lifetime < float("inf")) or age >= lifetime:
            return False, None
        return True, lifetime - age
    if "expires" in headers:
        try:
            expires = parsedate_to_datetime(headers["expires"])
        except (TypeError, ValueError, IndexError):
            return False, None
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        remaining = expires.timestamp() - (time.time() if now is None else now)
        if remaining <= 0.0:
            return False, None
        return True, remaining
    return True, None


def _read(directory: Path, key: str, ttl: float, now: float) -> tuple[dict[str, Any], bytes] | None:
    meta_path, body_path = _paths(directory, key)
    try:
        metadata = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(metadata, dict) or metadata.get("version") != 1 or metadata.get("key") != key:
            return None
        created = metadata.get("created_at")
        if not isinstance(created, (int, float)) or now - float(created) > ttl or float(created) > now + 5:
            return None
        fresh = metadata.get("fresh_for_seconds")
        if fresh is not None:
            if (type(fresh) not in (int, float) or fresh <= 0.0
                    or now - float(created) > float(fresh)):
                return None
        body = body_path.read_bytes()
    except (OSError, ValueError, TypeError, UnicodeError):
        return None
    digest = hashlib.sha256(body).hexdigest()
    if digest != metadata.get("body_sha256") or len(body) != metadata.get("size_bytes"):
        return None
    return metadata, body


def _storeable(result: Any) -> bool:
    if result.status != 200:
        return False
    headers = {str(key).lower(): str(value) for key, value in result.headers.items()}
    if "set-cookie" in headers or "set-cookie2" in headers:
        return False
    shareable, _freshness = _freshness_seconds(headers)
    return shareable


def _write(directory: Path, key: str, result: Any, *, now: float) -> None:
    meta_path, body_path = _paths(directory, key)
    body = bytes(result.body)
    headers = {str(k).lower(): str(v) for k, v in result.headers.items()}
    shareable, fresh_for = _freshness_seconds(headers, now)
    if not shareable:
        raise ValueError("response is not shareable")
    metadata = {
        "version": 1,
        "key": key,
        "created_at": now,
        "final_url": str(result.final_url),
        "status": int(result.status),
        "headers": {str(k): str(v) for k, v in result.headers.items()},
        "elapsed_seconds": float(result.elapsed_seconds),
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "size_bytes": len(body),
    }
    if fresh_for is not None:
        metadata["fresh_for_seconds"] = fresh_for
    atomic_write(body_path, body)
    atomic_write(meta_path, json.dumps(metadata, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _from_cache(request: Any, key: str, metadata: dict[str, Any], body: bytes, outcome: str) -> Any:
    from ..core.models import FetchResult

    result = FetchResult(
        request=request,
        final_url=str(metadata.get("final_url") or request.url),
        status=int(metadata.get("status", 200)),
        headers={str(k): str(v) for k, v in (metadata.get("headers") or {}).items()},
        body=body,
        elapsed_seconds=float(metadata.get("elapsed_seconds") or 0.0),
    )
    result.meta["shared_fetch"] = {"key": key, "outcome": outcome}
    return result


def fetch_shared(
    key: str, request: Any, config: Any, *, fetcher: Any,
    cancelled: Callable[[], bool] | None = None,
) -> Any:
    """Use a fresh shared entry or perform one locked physical fetch and publish it."""
    directory, ttl = _directory(config)
    now = time.time()
    hit = _read(directory, key, ttl, now)
    if hit is not None:
        return _from_cache(request, key, hit[0], hit[1], "hit")
    lock_path = directory / "locks" / key[:2] / f"{key}.lock"
    local = _local_lock(lock_path)
    while True:
        if cancelled is not None and cancelled():
            raise TaskStoppedError("共享获取等待已取消")
        if not local.acquire(timeout=0.05):
            time.sleep(0.01)
            continue
        try:
            try:
                with file_lock(lock_path, timeout=0.05):
                    if cancelled is not None and cancelled():
                        raise TaskStoppedError("共享获取等待已取消")
                    now = time.time()
                    hit = _read(directory, key, ttl, now)
                    if hit is not None:
                        return _from_cache(request, key, hit[0], hit[1], "hit")
                    result = fetcher.fetch(request)
                    if _storeable(result):
                        _write(directory, key, result, now=time.time())
                        outcome = "filled"
                    else:
                        outcome = "bypass"
                    result.meta["shared_fetch"] = {"key": key, "outcome": outcome}
                    return result
            except FileLockBusyError:
                pass
        finally:
            local.release()
        time.sleep(0.01)
