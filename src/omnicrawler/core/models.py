from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace
from typing import Any

HTML_FALLBACK_TEXT_LIMIT = 5000


@dataclass(slots=True)
class CrawlRequest:
    url: str
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes | None = None
    kind: str = "page"
    render: bool = False
    priority: float = 0.0
    depth: int = 0
    parent_url: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    #: frontier 认领时钉住的**行身份**（由 `state_store_queue.QueueMixin.claim` 写入）。
    #: 落盘的头是脱敏过的（`core.utils.redact_headers` 会删掉凭据头并改写值），
    #: 用它们重算指纹必然与行里的 fingerprint 分叉；认领出去的请求必须与行同身份，
    #: 否则 `mark_done` / `mark_failed` 影响 0 行（实测：行永远停在 in_progress）。
    #: 刻意**不放进 meta**：meta 会被发现出的子请求整体继承（`sources` / `site_adapters`
    #: 都是 `meta={**request.meta, ...}`），钉在 meta 上会让子请求全部塌成父请求的指纹。
    _fingerprint_pin: str | None = field(default=None, repr=False, compare=False)
    # S2.5.40：指纹惰性缓存（请求对象在生命周期内不可变）
    _fingerprint_cache: str | None = field(default=None, init=False, repr=False)

    @property
    def fingerprint(self) -> str:
        if self._fingerprint_cache is not None:
            return self._fingerprint_cache
        if self._fingerprint_pin:
            # 行身份优先于 meta 里的 override：override 是「重建请求时钉住原指纹」，
            # 而认领时行本身就是唯一真源。两者冲突时以行为准 —— 否则终态标记会落空。
            self._fingerprint_cache = self._fingerprint_pin
            return self._fingerprint_cache
        override = str(self.meta.get("_fingerprint_override", ""))
        if len(override) == 64 and all(char in "0123456789abcdefABCDEF" for char in override):
            self._fingerprint_cache = override.casefold()
            return self._fingerprint_cache
        stable = json.dumps(
            {
                "method": self.method.upper(),
                "url": self.url,
                # S2.5.5：指纹含规范化 headers（多语言/多身份采集不再误去重）。
                # 顺序无关，仅参与 sha256 摘要，不泄露 header 值本身。
                "headers": {key: value for key, value in sorted(self.headers.items())},
                "body": hashlib.sha256(self.body or b"").hexdigest(),
                "kind": self.kind,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        self._fingerprint_cache = hashlib.sha256(stable.encode("utf-8")).hexdigest()
        return self._fingerprint_cache

    def pin_fingerprint(self, fingerprint: str) -> CrawlRequest:
        """返回**钉住**给定指纹的自身（供 frontier 认领时恢复行身份）。

        与 `meta["_fingerprint_override"]` 的区别：override 会随 `meta` 被发现出的
        子请求整体继承（`sources` / `site_adapters` 都是 `meta={**request.meta, ...}`），
        钉在 meta 上会让子请求全部塌成父请求的指纹；本字段只属于这一个请求对象。
        """
        if not isinstance(fingerprint, str) or not fingerprint:
            raise ValueError("钉住的请求指纹必须是非空字符串")
        object.__setattr__(self, "_fingerprint_pin", fingerprint)
        object.__setattr__(self, "_fingerprint_cache", None)
        return self

    def with_url(self, new_url: str) -> CrawlRequest:
        """返回一个替换了 url 的新请求（其他字段浅拷贝，指纹缓存重置）。"""
        if new_url == self.url:
            return self
        new = replace(self, url=new_url)
        # init=False 的 _fingerprint_cache 必须走 object.__setattr__
        object.__setattr__(new, "_fingerprint_cache", None)
        # 换了 URL 就是另一个请求：行身份不再适用（`replace` 会保留 init 字段，必须显式清）。
        object.__setattr__(new, "_fingerprint_pin", None)
        return new

    def with_meta_update(self, updates: dict[str, Any]) -> CrawlRequest:
        """返回新请求，meta 合并 updates（值级覆盖），指纹缓存重置。"""
        if not updates:
            return self
        new_meta = {**self.meta, **updates}
        new = replace(self, meta=new_meta)
        object.__setattr__(new, "_fingerprint_cache", None)
        return new


@dataclass(slots=True, kw_only=True)
class StreamRecordRequest(CrawlRequest):
    """Host-assigned delivery slot for one message; not a new fetch identity."""

    event_number: int


@dataclass(slots=True, kw_only=True)
class ProjectedRecordRequest(CrawlRequest):
    """Internal host receipt for one verified projection, never decoded from plugin input."""

    source_key: str
    record_keys: tuple[str, ...]


@dataclass(slots=True)
class FetchResult:
    request: CrawlRequest
    final_url: str
    status: int
    headers: dict[str, str]
    body: bytes
    elapsed_seconds: float
    meta: dict[str, Any] = field(default_factory=dict)
    # S2.5.40：内容哈希惰性缓存（body 在结果生命周期内不可变）
    _content_hash_cache: str | None = field(default=None, init=False, repr=False)

    @property
    def content_type(self) -> str:
        return self.headers.get("content-type", "").split(";", 1)[0].strip().lower()

    @property
    def charset(self) -> str | None:
        match = re.search(
            r"""(?:^|;)\s*charset\s*=\s*["']?([A-Za-z0-9._-]+)""",
            self.headers.get("content-type", ""),
            flags=re.IGNORECASE,
        )
        return match.group(1).lower() if match else None

    @property
    def content_hash(self) -> str:
        if self._content_hash_cache is None:
            self._content_hash_cache = hashlib.sha256(self.body).hexdigest()
        return self._content_hash_cache

    def with_final_url(self, new_final_url: str) -> FetchResult:
        if new_final_url == self.final_url:
            return self
        return replace(self, final_url=new_final_url)

    def with_meta_update(self, updates: dict[str, Any]) -> FetchResult:
        if not updates:
            return self
        return replace(self, meta={**self.meta, **updates})


@dataclass(slots=True)
class ExtractedRecord:
    source_url: str
    record_type: str
    data: dict[str, Any]
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ProcessResult:
    records: list[ExtractedRecord] = field(default_factory=list)
    requests: list[CrawlRequest] = field(default_factory=list)
    artifact_path: str | None = None
    # Only an explicit response-shape contract can affirm a legitimate empty collection.
    confirmed_empty: bool = False
    # Optional, bounded machine-readable explanation, never an extra user record.
    extraction_diagnostic: dict[str, str | int] | None = None
    # Built-in fallback only; never include the discarded text or its source.
    html_fallback_text_truncations: int = 0
