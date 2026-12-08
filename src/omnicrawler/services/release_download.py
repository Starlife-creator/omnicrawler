"""HTTPS transport for the built-in, signed application release channel."""

from __future__ import annotations

import re
import ssl
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO, cast
from urllib.parse import urlsplit

from ..core.config import AppConfig
from ..core.errors import PolicyBlockedError
from ..core.utils import user_agent
from ..fetching.http_client import ExplicitProxyHandler, SafeRedirectHandler
from ..security.egress import EgressBroker
from ..security.policy import NetworkTargetPolicy
from .update_feed import DEFAULT_FEED_URL

_RELEASE_PATH = urlsplit(DEFAULT_FEED_URL).path.removesuffix("/latest/download")
_RELEASE_BASE = re.compile(
    rf"{re.escape(_RELEASE_PATH)}/(?:latest/download|download/[A-Za-z0-9][\w.-]*)",
    re.ASCII | re.IGNORECASE,
)
_ASSET_NAME = re.compile(r"[A-Za-z0-9][\w.-]*", re.ASCII)
_GITHUB_HOST = "github.com"
_ASSET_HOSTS = frozenset({"release-assets.githubusercontent.com", "objects.githubusercontent.com"})
_PURPOSE = "app-update"


def is_official_release_base(base: str) -> bool:
    try:
        url = urlsplit(base)
        return (
            url.scheme == "https"
            and url.hostname == _GITHUB_HOST
            and url.port in (None, 443)
            and url.username is None
            and not url.query
            and not url.fragment
            and _RELEASE_BASE.fullmatch(url.path.rstrip("/")) is not None
        )
    except ValueError:
        return False


class _OfficialReleasePolicy(NetworkTargetPolicy):
    """An exact HTTPS origin check, with name resolution left to the OS or proxy."""

    def allowed(self, url: str) -> tuple[bool, str]:
        try:
            parts = urlsplit(url)
            if parts.scheme == "https" and parts.port in (None, 443) and parts.username is None:
                if parts.hostname in _ASSET_HOSTS:
                    return True, ""
                parent, _, name = parts.path.rpartition("/")
                if parts.hostname == _GITHUB_HOST and _ASSET_NAME.fullmatch(name) and _RELEASE_BASE.fullmatch(parent):
                    return True, ""
        except ValueError:
            pass
        return False, "官方更新仅允许访问该项目的 GitHub HTTPS 发布资产"

    def approved_addresses(self, host: str, port: int) -> tuple[str, ...]:
        # The TLS connection still authenticates the exact release hostname.
        # A TUN fake address or a trusted proxy may only be an intermediate hop.
        if port != 443 or (host.casefold() != _GITHUB_HOST and host.casefold() not in _ASSET_HOSTS):
            raise PolicyBlockedError("官方更新目标主机或端口未获批准")
        return (host,)


class _ReleaseRedirectHandler(SafeRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urllib may copy this header to the new request. Let the proxy handler
        # add it afresh only if the redirect is actually sent through the proxy.
        req.remove_header("Proxy-authorization")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _ReleaseProxyHandler(ExplicitProxyHandler):
    def __init__(self, configured_proxy: str) -> None:
        self._explicit = bool(configured_proxy)
        proxy = configured_proxy or urllib.request.getproxies().get("https", "")
        super().__init__({"https": proxy} if proxy else {})

    def proxy_open(self, req, proxy, protocol):
        if not self._explicit and req.host and urllib.request.proxy_bypass(req.host):
            return None
        if "://" not in proxy:
            proxy = f"http://{proxy}"
        # urllib establishes CONNECT before wrapping TLS to the release host.
        # Requiring an HTTP proxy URL prevents a silent downgrade of HTTPS-to-proxy.
        if urlsplit(proxy).scheme != "http":
            raise PolicyBlockedError("官方更新的代理入口须使用 HTTP CONNECT，请选择代理的 HTTP 端口")
        return super().proxy_open(req, proxy, protocol)


@contextmanager
def open_official_release(base: str, name: str, config: AppConfig) -> Iterator[BinaryIO]:
    if not is_official_release_base(base) or _ASSET_NAME.fullmatch(name) is None:
        raise PolicyBlockedError("官方更新资产路径无效")
    policy = _OfficialReleasePolicy(config)
    broker = EgressBroker(config, policy=policy)
    http = config.section("http")
    request = urllib.request.Request(f"{base.rstrip('/')}/{name}", headers={"User-Agent": user_agent()})
    with broker.request(request.full_url, purpose=_PURPOSE, headers=request.headers):
        proxy = str(http.get("proxy") or "").strip()
        opener = urllib.request.build_opener(
            _ReleaseProxyHandler(proxy),
            _ReleaseRedirectHandler(policy, int(http.get("max_redirects", 10)), broker, purpose=_PURPOSE),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()),
        )
        with opener.open(request, timeout=15) as response:
            yield cast(BinaryIO, response)
