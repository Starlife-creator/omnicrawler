"""Read-only transport for an offline, ephemeral Playwright trial context."""
from __future__ import annotations

import threading
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from ..core.config import AppConfig
from ..core.errors import ResponseTooLargeError
from ..core.utils import canonicalize_url
from ..security.egress import EgressBroker
from ..security.policy import HostRateLimiter, RobotsPolicy, ScopePolicy
from .http_client import HTTPFetcher, build_safe_opener


@dataclass
class TrialResources:
    """All nested requests share the main task's actual controls and budgets.

    The browser has no live transport. Only the host's pinned HTTP opener may
    satisfy intercepted requests, so redirects never run outside this guard.
    """

    config: AppConfig
    scope: ScopePolicy
    robots: RobotsPolicy
    limiter: HostRateLimiter
    egress: EgressBroker
    _local: threading.local = field(default_factory=threading.local)

    def fulfill(self, route: Any, target_url: str) -> None:
        req = route.request
        url = req.url
        parts, target = urlsplit(url), urlsplit(target_url)
        if (req.method not in {"GET", "HEAD"} or parts.scheme not in {"http", "https"}
                or parts.username is not None or (parts.scheme, parts.netloc) != (target.scheme, target.netloc)
                or not self.scope.allowed(url, target_url)[0] or not self.robots.allowed(url)):
            raise PermissionError("试跑仅允许已授权的同源只读资源")
        if req.is_navigation_request():
            if canonicalize_url(url, url) != canonicalize_url(target_url, target_url):
                raise PermissionError("试跑不跟随页面跳转")
        else:
            # The top-level navigation already waited in BrowserFetcher.fetch.
            self.limiter.wait(url)
        http = self.config.section("http")
        headers = {"User-Agent": str(http["user_agent"]), "Accept-Encoding": "identity",
                   "Accept": str(req.headers.get("accept", "*/*"))}
        self.egress.authorize(url, purpose="browser", headers=headers)
        if not hasattr(self._local, "opener"):
            self._local.opener = build_safe_opener(self.config, target_policy=self.egress.policy,
                                                   include_cookies=False, allow_redirects=False)
        request = urllib.request.Request(url, headers=headers, method=req.method)
        maximum = int(http.get("max_response_bytes", 50_000_000))
        try:
            response = self._local.opener.open(request, timeout=float(http.get("timeout_seconds", 25)))
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            if 300 <= response.status < 400:
                raise PermissionError("试跑不跟随重定向")
            body = response.read(maximum + 1)
            self.egress.record_response(len(body), url=url)
            if len(body) > maximum:
                raise ResponseTooLargeError("试跑资源超过响应大小限制")
            body = HTTPFetcher._decode_content(body, response.headers.get("Content-Encoding", ""), maximum)
            # Never replay cookies, alternate services, refresh redirects, hop-by-hop
            # transport headers or a compressed Content-Length into the context.
            safe = {k: v for k, v in response.headers.items() if k.lower() in {
                "content-type", "content-security-policy", "x-frame-options", "x-content-type-options",
                "cross-origin-embedder-policy", "cross-origin-opener-policy", "cross-origin-resource-policy",
                "permissions-policy", "referrer-policy",
            }}
            route.fulfill(status=response.status, headers=safe, body=body)
