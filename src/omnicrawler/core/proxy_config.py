"""Validate an explicitly configured HTTP(S) proxy without echoing credentials or contacting it."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True, slots=True, repr=False)
class ProxyEndpoint:
    server: str
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)

    def browser_options(self) -> dict[str, str]:
        options = {"server": self.server}
        if self.username is not None and self.password is not None:
            options.update(username=self.username, password=self.password)
        return options


def parse_proxy_endpoint(value: object) -> ProxyEndpoint:
    """The returned server is credential-free; exception text never includes the supplied URL."""
    if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("http.proxy 须为 HTTP(S) 地址，不得含空白字符")
    try:
        parts = urlsplit(value)
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise ValueError("http.proxy 主机或端口格式无效") from None
    if parts.scheme not in {"http", "https"} or not host or port == 0:
        raise ValueError("http.proxy 须为具有有效主机的 HTTP(S) 地址")
    if parts.path not in {"", "/"} or "?" in value or "#" in value or "\\" in parts.netloc:
        raise ValueError("http.proxy 只能指定代理主机和端口，不能有路径、查询或片段")
    authority = parts.netloc.rsplit("@", 1)[-1]
    if authority.endswith(":"):
        raise ValueError("http.proxy 端口不能为空")
    username = password = None
    if "@" in parts.netloc:
        credentials = parts.netloc.rsplit("@", 1)[0]
        if (not parts.username or not parts.password or "@" in credentials
                or re.search(r"%(?![0-9a-fA-F]{2})", credentials)):
            raise ValueError("http.proxy 认证须包含完整的用户名和口令；保留字符需正确编码")
        try:
            username, password = unquote(parts.username, errors="strict"), unquote(parts.password, errors="strict")
        except UnicodeDecodeError:
            raise ValueError("http.proxy 认证编码无效") from None
        if ":" in username:
            raise ValueError("http.proxy 的 Basic 认证用户名不能包含冒号")
        if any(ord(c) < 32 or ord(c) == 127 for c in username + password):
            raise ValueError("http.proxy 认证不能含控制字符")
    return ProxyEndpoint(parts.scheme + "://" + authority, username, password)
