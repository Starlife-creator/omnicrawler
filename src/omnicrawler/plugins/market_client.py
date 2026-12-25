"""Curated plugin-market client.

Fetches the catalog from a configurable base URL (GitHub raw by default,
mirror/self-hosted for migration) and installs signed plugins after an
offline ed25519 verification. No network trust is used — only the bundled
trust root validates downloads (fail-closed).

Migration note: the catalog base is fully determined by ``catalog_url``.
Moving the ``registry/`` subtree to a new repo/service only requires changing
that one value; every path inside ``catalog.json`` is relative to it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import time
import urllib.request
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, cast

from ..core.errors import PolicyBlockedError
from ..security.egress import EgressBroker
from ..security.redaction import redact_log_text
from .signing import verify_bytes

LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 15.0
_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
# 模板 ID 允许层级命名（如 generic/single-page）；禁止 .. / 空段 / 首尾斜杠
_TEMPLATE_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*(?:/[a-z0-9_-]+)*$")
_USER_AGENT = "OmniCrawler-Market/1.0"
# 安装元数据锁文件：记录安装时的文件哈希，防市场仓库被篡改后已装文件被静默替换
_INSTALL_META = ".omnicrawler-install.json"


def _is_remote(url: str) -> bool:
    return url.startswith(("http://", "https://"))


def _market_opener(egress: EgressBroker) -> urllib.request.OpenerDirector:
    """市场下载复用任务抓取的安全 opener。

    本地导入避免模块环（``fetching.http_client`` 依赖 ``core.config``，而本模块被
    GUI/插件两侧引用）。语义与 ``RobotsPolicy._safe_opener`` 一致：出口策略、代理、
    DNS 固定与逐地址回退都交给同一条实现，市场不再自带一套网络行为。
    """
    from ..fetching.http_client import build_safe_opener

    return build_safe_opener(
        egress.config,
        target_policy=egress.policy,
        include_cookies=False,
        egress=egress,
        purpose="plugin",
    )


@contextmanager
def _open_resource(
    url_or_path: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    egress: EgressBroker | None = None,
    headers: dict[str, str] | None = None,
) -> Iterator[BinaryIO]:
    if _is_remote(url_or_path):
        request_headers = {"User-Agent": _USER_AGENT}
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(url_or_path, headers=request_headers)
        if egress is None:
            # B01-011：egress=None 时拒绝出网（fail-closed）——市场下载必须显式
            # 提供出口策略，杜绝裸 urlopen 绕过策略/预算/审计边界。
            err = PolicyBlockedError(f"市场下载缺少出口策略，已阻止访问: {url_or_path}")
            err.suggestion = "请通过 GUI 市场面板发起下载（内部会构建 EgressBroker）"
            raise err
        # 走与任务抓取同一条出口（#74 §1）：
        # - 认 `http.proxy`：此前裸 urlopen 完全不走代理，代理用户必然超时；
        # - 有代理时源站 DNS 交给代理解析，不会再被「加速器把域名指到回环地址」
        #   判成内网目标而整条下载失败；
        # - DNS 答案逐地址尝试，AAAA 无路由时会回退到 IPv4，而不是整体超时；
        # - 重定向仍过策略与审计（SafeRedirectHandler），而不是跟随任意跳转。
        opener = _market_opener(egress)
        with egress.request(url_or_path, purpose="plugin", headers=request.headers):
            with opener.open(request, timeout=timeout) as response:
                yield cast(BinaryIO, response)
    else:
        with Path(url_or_path).open("rb") as stream:
            yield stream


def _read(
    url_or_path: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    egress: EgressBroker | None = None,
) -> bytes:
    with _open_resource(url_or_path, timeout=timeout, egress=egress) as stream:
        return stream.read()


def _join(base: str, rel: str) -> str:
    """Join a catalog-relative path to the catalog base URL/path."""
    if _is_remote(base):
        return base.rstrip("/") + "/" + rel.lstrip("/")
    return str(Path(base) / rel)


def fetch_resource(
    catalog_url: str,
    rel: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    egress: EgressBroker | None = None,
) -> bytes:
    """Fetch an arbitrary catalog-relative resource (e.g. a listing file)."""
    return _read(_join(catalog_url, rel), timeout=timeout, egress=egress)


@contextmanager
def open_resource(
    catalog_url: str,
    rel: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    egress: EgressBroker | None = None,
    headers: dict[str, str] | None = None,
) -> Iterator[BinaryIO]:
    """Stream a resource through the same transport policy as fetch_resource."""
    with _open_resource(_join(catalog_url, rel), timeout=timeout, egress=egress, headers=headers) as stream:
        yield stream


def fetch_catalog(
    catalog_url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    egress: EgressBroker | None = None,
) -> dict[str, Any]:
    """Fetch and parse ``catalog.json`` from ``catalog_url`` (remote or local)."""
    raw = fetch_resource(catalog_url, "catalog.json", timeout=timeout, egress=egress)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"catalog.json 解析失败: {exc}") from exc
    if not isinstance(data.get("plugins"), list):
        raise ValueError("catalog.json 缺少 plugins 数组")
    return data


#: 信任信号三级（#77 设计要点 6）：进 UI/CLI 徽标，避免用户误以为"都经官方审核"。
TRUST_OFFICIAL = "official"
TRUST_COMMUNITY = "community"

_TRUST_BY_KIND = {
    "curated": TRUST_OFFICIAL,
    "community": TRUST_COMMUNITY,
    "topic": TRUST_COMMUNITY,
}


def trust_level(kind: str) -> str:
    """索引类型 → 信任信号级别（``curated`` ⇒ official，其余 ⇒ community）。"""
    return _TRUST_BY_KIND.get(str(kind), TRUST_COMMUNITY)


def aggregate_catalogs(
    sources: Sequence[Mapping[str, Any]],
    *,
    official_trust_source: str = "",
    cache_root: str | Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    egress: EgressBroker | None = None,
) -> dict[str, Any]:
    """多索引聚合（#77 Phase 1）：**逐源独立验签** → 合并 → 去重 → 标信任级。

    与单源路径同一条安全语义，差别只在"源"变成了复数：

    * 每个源**各自**用它的信任根验签（``trust`` 留空 ⇒ 官方内置信任根）；
      **信任根为空 ⇒ 该源直接判失败**（fail-closed：宁可不显示，也不"不验签就用"）；
    * 每个源的离线快照**分别保存**（``catalog_cache_path`` 按 URL 派生，天然隔离）；
    * **失败可见**：取数/验签失败的源照样出现在 ``sources`` 里并带 ``error``，
      绝不静默丢弃（否则用户以为"就这么多"）；
    * 条目一律带 ``_source`` / ``_trust`` / ``_kind``，供 UI 徽标；
    * 去重键 ``(id, creator_fingerprint)``：同一 id 从**不同指纹**出现 ⇒ 双方都标
      ``_conflict``（不静默择一，交用户判断）；同一 id+指纹多处出现 ⇒ 按 ``priority``
      （小的优先）择一，并在 ``_sources`` 里保留全部来源。
    """
    merged: dict[tuple[str, str, tuple[str, ...]], dict[str, Any]] = {}
    seen_sources_by_id: dict[tuple[str, str], set[tuple[str, ...]]] = {}
    source_report: list[dict[str, Any]] = []
    benchmark_roots: dict[str, str] = {}
    conflicted_benchmark_roots: set[str] = set()

    def _report(url: str, kind: str, ok: bool, error: str, count: int) -> None:
        # ★ 2026-12-03：**市场源 URL 可能带凭据**（私有镜像常用 `https://u:token@host`）。
        #   这份报告会经 3 条路径出去：界面上的「哪些源失败」、
        #   `MarketAggregationError.sources`、以及 `--json` 的 stdout。
        #   实测：带凭据的源失败时，URL 原样出现在上述三处。
        #
        # ★★ 2026-12-03（第二次）：上一次用的是 `redact_url`，它**只管 userinfo**。
        #   私有镜像另一种很常见的形态是 `?token=`/`?api_key=`，那一类原样导出：
        #
        #       https://mirror.example/index.json?token=tok_1
        #       redact_url      -> …?token=tok_1            ← 漏
        #       redact_log_text -> …?token=<redacted>       ← 对
        #
        #   同一个字符串走四条出口，必须用**严格的那个**。
        source_report.append(
            {
                "url": redact_log_text(url),
                "kind": kind,
                "trust": trust_level(kind),
                "ok": ok,
                "error": error,
                "count": count,
            }
        )

    for source_index, raw_source in enumerate(sources):
        url = str(raw_source.get("url") or "").strip()
        kind = str(raw_source.get("kind") or "community")
        if not raw_source.get("enabled", True):
            _report(url, kind, False, "已禁用", 0)
            continue
        trust = str(raw_source.get("trust") or "").strip() or official_trust_source
        if not trust:
            _report(url, kind, False, "未配置信任根（fail-closed，拒绝不验签使用）", 0)
            continue
        try:
            catalog = fetch_catalog_verified(
                url,
                trust,
                cache_path=(catalog_cache_path(cache_root, url) if cache_root is not None else None),
                timeout=timeout,
                egress=egress,
            )
        except Exception as exc:  # noqa: BLE001 - 逐源失败必须可见（不含静默降级）
            _report(url, kind, False, redact_log_text(f"{type(exc).__name__}: {exc}"), 0)
            continue

        priority = int(raw_source.get("priority", 100))
        count = 0
        offered_roots = catalog.get("benchmark_trusted_keys")
        if isinstance(offered_roots, Mapping):
            for key_id, pem in offered_roots.items():
                if not isinstance(key_id, str) or not isinstance(pem, str) or not key_id.strip() or not pem.strip():
                    continue
                key_id = key_id.strip()
                if key_id in conflicted_benchmark_roots:
                    continue
                previous_pem = benchmark_roots.get(key_id)
                if previous_pem is not None and previous_pem != pem.strip():
                    conflicted_benchmark_roots.add(key_id)
                    benchmark_roots.pop(key_id, None)
                elif previous_pem is None:
                    benchmark_roots[key_id] = pem.strip()
        for package_type, entries in (
            ("plugin", catalog.get("plugins") or []),
            ("template", catalog.get("templates") or []),
            # 组件三栏之一。此前聚合只覆盖 plugin/template，
            # 导致用户在镜像源里配了组件也永远看不到（实测）。
            ("component", catalog.get("components") or []),
        ):
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                entry_id = str(entry.get("id") or "").strip()
                if not entry_id:
                    continue
                fingerprint = str(entry.get("creator_fingerprint") or "").strip()
                labelled = dict(entry)
                labelled["_package_type"] = package_type
                labelled["_source"] = url
                labelled["_source_index"] = source_index
                labelled["_trust"] = trust_level(kind)
                labelled["_kind"] = kind
                labelled["_priority"] = priority
                identity: tuple[str, ...] = (fingerprint,)
                if package_type == "component":
                    # A shared publisher name is not identity. Old entries stay source-bound;
                    # a different recipe under the same id/signing key stays independently selectable.
                    digest = str(entry.get("recipe_digest") or "").strip()
                    verified = (
                        len(fingerprint) == 32
                        and len(digest) == 64
                        and all(c in "0123456789abcdef" for c in fingerprint + digest)
                    )
                    identity = (fingerprint, digest) if verified else ("unverified", url, digest)
                    labelled["_creator_known"] = verified
                key = (package_type, entry_id, identity)
                previous = merged.get(key)
                if previous is None:
                    labelled["_sources"] = [url]
                    merged[key] = labelled
                else:
                    previous["_sources"] = [*previous.get("_sources", []), url]
                    if priority < int(previous.get("_priority", 100)):
                        labelled["_sources"] = previous["_sources"]
                        merged[key] = labelled
                seen_sources_by_id.setdefault((package_type, entry_id), set()).add(identity)
                count += 1
        source_report.append(
            {
                "url": redact_log_text(url),
                "kind": kind,
                "trust": trust_level(kind),
                "ok": True,
                "_source_index": source_index,
                "error": "",
                "count": count,
                # 索引新鲜度：镜像源常有同步周期（数分钟至数小时），
                # 用户需要知道"这个源的数据有多旧"。没有这两个字段，
                # 镜像滞后会以"看不到刚发布的版本"的形式静默发生。
                "generated_at": str(catalog.get("generated_at") or ""),
                "sequence": catalog.get("sequence"),
            }
        )

    # 同一 id 出现多个指纹 ⇒ 双方标记冲突（不静默择一）
    conflicted_ids = {i for i, fps in seen_sources_by_id.items() if len(fps) > 1}
    for entry in merged.values():
        entry["_conflict"] = (str(entry["_package_type"]), str(entry.get("id"))) in conflicted_ids

    ordered = sorted(
        merged.values(),
        key=lambda e: (int(e.get("_priority", 100)), str(e.get("id") or "")),
    )
    return {
        "plugins": [e for e in ordered if e.get("_package_type") == "plugin"],
        "templates": [e for e in ordered if e.get("_package_type") == "template"],
        "components": [e for e in ordered if e.get("_package_type") == "component"],
        "sources": source_report,
        "conflicts": sorted({entry_id for _, entry_id in conflicted_ids}),
        "benchmark_trusted_keys": benchmark_roots,
    }


def catalog_cache_path(cache_root: str | Path, catalog_url: str) -> Path:
    """Return a source-specific replay cache path without exposing the URL."""
    source_id = hashlib.sha256(catalog_url.encode("utf-8")).hexdigest()[:24]
    return Path(cache_root) / f"catalog-{source_id}.json"


def fetch_catalog_verified(
    catalog_url: str,
    trust_source: str,
    *,
    cache_path: str | Path | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    egress: EgressBroker | None = None,
    _record_content_sha256: Callable[[str], None] | None = None,
    _unique_cache_temporary: bool = False,
) -> dict[str, Any]:
    """Fetch a catalog only after signature and anti-replay verification.

    Parsing happens after signature verification so no attacker-controlled
    catalog field is consumed before the market trust root has authenticated
    the exact bytes.  When ``cache_path`` is supplied, an older signed catalog
    is rejected and the cache advances only after all checks pass.
    """
    from .catalog_trust import (
        check_catalog_stale,
        load_cached_catalog,
        save_cached_catalog,
        verify_catalog_signature,
    )

    raw = fetch_resource(catalog_url, "catalog.json", timeout=timeout, egress=egress)
    signature = fetch_resource(catalog_url, "catalog.json.sig", timeout=timeout, egress=egress)
    if not verify_catalog_signature(raw, signature, trust_source):
        raise PermissionError("catalog.json 签名校验失败（fail-closed）")
    try:
        catalog = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"catalog.json 解析失败: {exc}") from exc
    if not isinstance(catalog, dict) or not isinstance(catalog.get("plugins"), list):
        raise ValueError("catalog.json 缺少 plugins 数组")
    if "templates" in catalog and not isinstance(catalog["templates"], list):
        raise ValueError("catalog.json templates 必须是数组")

    resolved_cache = Path(cache_path) if cache_path is not None else None
    cached = load_cached_catalog(resolved_cache) if resolved_cache is not None else None
    accepted, reason = check_catalog_stale(catalog, cached)
    if not accepted:
        raise PermissionError(reason)
    if resolved_cache is not None:
        if _unique_cache_temporary:
            save_cached_catalog(resolved_cache, catalog, _unique_temporary=True)
        else:
            save_cached_catalog(resolved_cache, catalog)
    if _record_content_sha256 is not None:
        # The install receipt records these verified bytes, not reserialized JSON or a later fetch.
        _record_content_sha256(_sha256(raw))
    return catalog


def catalog_entry_identity(entry: dict[str, Any]) -> str:
    """Identify the signed entry as shown; source aggregation labels are not payload."""
    payload = {key: value for key, value in entry.items() if not key.startswith("_")}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _check_selected_entry(entry: dict[str, Any], expected_entry_sha256: str | None) -> None:
    if expected_entry_sha256 is not None and catalog_entry_identity(entry) != expected_entry_sha256:
        raise ValueError("Selected market entry changed; refresh and confirm again")


def resolve_entry(catalog: dict[str, Any], plugin_id: str) -> dict[str, Any]:
    for entry in catalog.get("plugins", []):
        if entry.get("id") == plugin_id:
            return entry
    raise KeyError(f"catalog 中无此插件: {plugin_id}")


def resolve_template_entry(catalog: dict[str, Any], template_id: str) -> dict[str, Any]:
    for entry in catalog.get("templates", []):
        if entry.get("id") == template_id:
            return entry
    raise KeyError(f"catalog 中无此模板: {template_id}")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _market_install_origin(catalog_url: str, trust_source: str) -> dict[str, str]:
    from .identity import public_key_bytes_from_pem

    # Do not put catalog credentials or public-key paths in installation receipts.
    return {
        "catalog_sha256": _sha256(catalog_url.encode("utf-8")),
        "maintainer_sha256": _sha256(public_key_bytes_from_pem(trust_source)),
    }


def _write_install_meta(
    dest_dir: Path,
    *,
    plugin_id: str,
    main_name: str,
    sig_name: str,
    main_bytes: bytes,
    sig_bytes: bytes,
    origin: dict[str, str],
    extra_files: dict[str, bytes] | None = None,
    catalog_content_sha256: str | None = None,
) -> None:
    """写安装元数据锁文件（插件/模板通用）。

    ``extra_files``：额外落盘文件（如创作者轨 creator.sig/creator.identity）的
    {文件名: 字节} 映射，其 sha256 一并记录进锁文件，防被单独替换（B01-003）。
    """
    meta: dict[str, Any] = {
        "schema_version": 1,
        "plugin_id": plugin_id,
        "plugin_file": main_name,
        "plugin_sha256": _sha256(main_bytes),
        "signature_file": sig_name,
        "signature_sha256": _sha256(sig_bytes),
        "installed_at": datetime.now(UTC).isoformat(),
        "market_origin": origin,
    }
    if catalog_content_sha256 is not None:
        meta["catalog_content_sha256"] = catalog_content_sha256
    if extra_files:
        meta["extra_files"] = {name: _sha256(data) for name, data in extra_files.items()}
    (dest_dir / _INSTALL_META).write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _verify_install_meta(dest_dir: Path, *, main_name: str) -> tuple[bool, str]:
    """校验安装元数据。

    B01-010：元数据缺失时**显式记录并退化为纯签名校验**（旧版安装兼容），
    而非静默通过——签名校验始终执行，锁文件仅提供哈希级防篡改的额外层。
    """
    meta_path = dest_dir / _INSTALL_META
    if not meta_path.is_file():
        LOGGER.info("安装元数据不存在（旧版安装或无锁文件），退化为纯签名校验: %s", dest_dir)
        return True, ""
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        return False, f"安装元数据损坏: {exc}"
    if meta.get("plugin_file") != main_name:
        return False, "安装元数据与插件文件不匹配"
    current = _sha256((dest_dir / main_name).read_bytes())
    if current != meta.get("plugin_sha256"):
        return False, "安装哈希校验失败（插件文件与安装时记录不一致）"
    return True, ""


#: 安装暂存目录名：``.{插件目录名}.staging-{uuid4().hex}``（与安装时的构造一致）
_STAGING_DIR_RE = re.compile(r"^\..+\.staging-[0-9a-f]{32}$")
#: 暂存目录回收年龄：安装是「写完再原子替换」，超过这个年龄的暂存必然是中断残留
STAGING_MAX_AGE_SECONDS = 24 * 3600.0


def cleanup_stale_staging(
    dest_root: str | Path,
    *,
    max_age_seconds: float = STAGING_MAX_AGE_SECONDS,
) -> list[str]:
    """回收中断安装遗留的 staging 目录，返回被清理的目录名（#74 §5）。

    安装流程是「先写 ``.{name}.staging-{uuid}`` 再 ``os.replace`` 成正式目录」，
    ``finally`` 里的清理在进程被硬杀时不会执行 ⇒ 残留且永不回收。这里按**年龄**
    判定而不是「一律删除」，避免删掉另一个进程正在写入的暂存目录。
    """
    root = Path(dest_root)
    if not root.is_dir():
        return []
    now = time.time()
    removed: list[str] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or not _STAGING_DIR_RE.match(entry.name):
            continue
        try:
            age = now - entry.stat().st_mtime
        except OSError:
            continue
        if age < max_age_seconds:
            continue
        try:
            shutil.rmtree(entry)
        except OSError as exc:
            LOGGER.warning("failed to reclaim stale staging dir %s: %s", entry.name, exc)
            continue
        removed.append(entry.name)
    if removed:
        LOGGER.info("reclaimed stale plugin staging dirs: %s", ", ".join(removed))
    return removed


def _download_manifest_package(
    entry: dict[str, Any],
    catalog_url: str,
    dest_dir: Path,
    trust_source: str,
    *,
    main_name: str,
    timeout: float,
    egress: EgressBroker | None,
    tombstones: list[dict[str, Any]] | None = None,
    plugin_id: str | None = None,
    origin_catalog_url: str | None = None,
    catalog_content_sha256: str | None = None,
) -> Path:
    """Download and verify every creator-signed payload byte before install."""
    from pathlib import PurePosixPath

    from .identity import public_key_bytes_from_pem
    from .package_manifest import (
        CREATOR_SIGNATURE_NAME,
        MAINTAINER_SIGNATURE_NAME,
        MANIFEST_NAME,
        verify_package,
    )

    manifest_rel = str(entry["package_manifest_file"])
    manifest_bytes = fetch_resource(catalog_url, manifest_rel, timeout=timeout, egress=egress)
    manifest = json.loads(manifest_bytes.decode("utf-8"))
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise PermissionError("市场 package manifest 的 files 非法")
    base = PurePosixPath(manifest_rel).parent
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    # Do not move a child of TemporaryDirectory into the final install path.
    # Python creates that container with owner-only ACLs on Windows; moving its
    # child preserves the restrictive ACL and can make the installed plugin
    # unreadable to later host/sandbox processes. A direct sibling mkdir uses
    # the normal inherited ACL while retaining an atomic final rename.
    staging = dest_dir.with_name(f".{dest_dir.name}.staging-{uuid.uuid4().hex}")
    staging.mkdir()
    try:
        (staging / MANIFEST_NAME).write_bytes(manifest_bytes)
        signatures = {
            CREATOR_SIGNATURE_NAME: str(entry["creator_package_signature_file"]),
            MAINTAINER_SIGNATURE_NAME: str(entry["maintainer_package_signature_file"]),
            "creator.sig": str(entry.get("creator_signature_file") or ""),
            f"{main_name}.sig": str(entry["signature_file"]),
        }
        for name, rel in signatures.items():
            if rel:
                (staging / name).write_bytes(fetch_resource(catalog_url, rel, timeout=timeout, egress=egress))
        for rel in sorted(files):
            safe = PurePosixPath(str(rel))
            if safe.is_absolute() or ".." in safe.parts or "\\" in str(rel):
                raise PermissionError(f"市场包包含非法路径: {rel}")
            target = staging / Path(*safe.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(
                fetch_resource(
                    catalog_url,
                    (base / safe).as_posix(),
                    timeout=timeout,
                    egress=egress,
                )
            )
        verified = verify_package(
            staging,
            maintainer_public_key=public_key_bytes_from_pem(trust_source),
            require_maintainer=True,
        )
        if verified.manifest_sha256 != entry.get("package_manifest_sha256"):
            raise PermissionError("市场包 manifest 哈希与 catalog 不一致")
        if verified.package_id != entry.get("id") or verified.version != entry.get("version"):
            raise PermissionError("市场包 ID/版本与 catalog 不一致")

        # G2（P0-1/P0-2）：现代整包路径同样执行吊销/墓碑裁决，与 legacy 单文件
        # 路径同口径——条目级 revoked/revoked_versions 与目录顶层 tombstones 任一
        # 命中即拒装，不再因走 manifest 路径而绕过吊销承诺。
        from .catalog_trust import check_revocation

        allowed, revocation_reason = check_revocation(
            entry,
            str(entry.get("version", "")),
            tombstones=tombstones,
            plugin_id=plugin_id or str(entry.get("id", "")),
        )
        if not allowed:
            raise PermissionError(f"插件 {entry.get('id')} 拒绝安装: {revocation_reason}（fail-closed 拒装）")
        if revocation_reason:
            LOGGER.warning("插件 %s: %s", entry.get("id"), revocation_reason)

        # ★ 2026-11-27：整包路径此前**不写安装锁文件**，而 legacy 单文件路径写。
        #   后果是 `_verify_install_meta` 在整包安装上永远走「无锁文件」分支 ⇒
        #   「安装哈希」这一层防篡改对所有现代包**静默失效**。
        #   锁文件记录的是「安装时落盘的那份字节」，与包签名是两层独立的保护：
        #   签名证明"来自作者"，锁文件发现"装完之后被改过"。
        (staging / _INSTALL_META).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_id": str(entry.get("id") or dest_dir.name),
                    "plugin_file": main_name,
                    "plugin_sha256": _sha256((staging / main_name).read_bytes()),
                    "signature_file": f"{main_name}.sig",
                    "signature_sha256": _sha256((staging / f"{main_name}.sig").read_bytes()),
                    "installed_at": datetime.now(UTC).isoformat(),
                    "package_manifest_sha256": verified.manifest_sha256,
                    "market_origin": _market_install_origin(origin_catalog_url or catalog_url, trust_source),
                    **(
                        {"catalog_content_sha256": catalog_content_sha256}
                        if catalog_content_sha256 is not None
                        else {}
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        if dest_dir.exists():
            backup = dest_dir.with_name(dest_dir.name + ".previous")
            if backup.exists():
                raise PermissionError(f"上次升级备份尚未处理: {backup}")
            dest_dir.replace(backup)
            try:
                os.replace(staging, dest_dir)
            except Exception:
                backup.replace(dest_dir)
                raise
            shutil.rmtree(backup)
        else:
            os.replace(staging, dest_dir)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    return dest_dir / main_name


def entry_source_base(entry: Mapping[str, Any], *, catalog_url: str) -> str:
    """条目该从**哪里**取清单与包：条目自己的 ``source_base`` 优先，否则回落到索引基址。

    #77 设计要点 3（「聚合而非搬运」）：官方/社区索引可以只**背书**、不搬运字节 ——
    条目用 ``source_base`` 指向**创作者自己的仓库**，索引只提供发现与签名信息。
    没有这一条，"社区索引聚合他人仓库"在实际安装时会去索引的基址找包（必然 404 或取错），
    也就是**设计上写着、跑起来走不通**。

    ★ 跟着索引给的基址去取包安全吗？安全，因为三条判据都没有被绕过：
    ① 包字节仍要用**创作者签名**验（`verify_bytes`/`_download_manifest_package`）；
    ② 还要对**清单里固化的 sha256**（time-of-check 后门防线）；
    ③ 目标主机照样过 **egress 策略**（`fetch_resource` 走 broker）。
    即：索引能决定"去哪儿取"，但决定不了"取到的东西算不算数"。

    ★ 判据只留这一处：`download_and_verify` 内部解析（它手里就有 entry），
    调用方（GUI/CLI）不必各自记得传基址 —— 少一个能写错的接线点。
    """
    declared = str(entry.get("source_base") or "").strip()
    return declared or catalog_url


def download_and_verify(
    plugin_id: str,
    catalog_url: str,
    dest_root: str | Path,
    trust_source: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    egress: EgressBroker | None = None,
    expected_entry_sha256: str | None = None,
) -> Path:
    """Download a plugin, verify its detached signature, and install it.

    Installs into ``dest_root/<plugin_id>/`` as ``plugin.py`` + ``plugin.py.sig``
    (+ ``listing.md`` when the catalog entry provides one). Raises on a bad id,
    download failure, or a signature mismatch (fail-closed).
    """
    if not _ID_RE.match(plugin_id):
        raise ValueError(f"非法插件 ID: {plugin_id}")
    cache = catalog_cache_path(Path(dest_root) / ".catalog-cache", catalog_url)
    catalog = fetch_catalog_verified(
        catalog_url,
        trust_source,
        cache_path=cache,
        timeout=timeout,
        egress=egress,
    )
    entry = resolve_entry(catalog, plugin_id)
    _check_selected_entry(entry, expected_entry_sha256)
    # G2（P0-1/P0-2）：入口先统一裁决吊销/墓碑——现代 manifest 与 legacy 单文件
    # 路径在选择安装形态前先被拦截；条目级 revoked 与目录顶层 tombstones 任一命中
    # 即拒装。已弃用（deprecated）仅提示放行。
    from .catalog_trust import check_revocation

    tombstones = catalog.get("tombstones")
    allowed, revocation_reason = check_revocation(
        entry,
        tombstones=tombstones,
        plugin_id=plugin_id,
    )
    if not allowed:
        raise PermissionError(f"插件 {plugin_id} 拒绝安装: {revocation_reason}（fail-closed 拒装）")
    if revocation_reason:
        LOGGER.warning("插件 %s: %s", plugin_id, revocation_reason)
    from .market_eligibility import require_catalog_compatibility

    require_catalog_compatibility(entry)
    # ★ 索引可以只背书、不搬运：条目用 `source_base` 指向创作者自己的仓库。
    #   清单与包都从**这个**基址取；下面三条判据（创作者签名 / 固化 sha256 / egress 策略）
    #   一个都不因此放松 —— 索引能决定"去哪儿取"，决定不了"算不算数"。
    asset_base = entry_source_base(entry, catalog_url=catalog_url)
    if entry.get("package_manifest_file"):
        return _download_manifest_package(
            entry,
            asset_base,
            Path(dest_root) / plugin_id,
            trust_source,
            main_name="plugin.py",
            timeout=timeout,
            egress=egress,
            tombstones=tombstones,
            plugin_id=plugin_id,
            origin_catalog_url=catalog_url,
        )
    plugin_bytes = fetch_resource(asset_base, entry["plugin_file"], timeout=timeout, egress=egress)
    sig_bytes = fetch_resource(asset_base, entry["signature_file"], timeout=timeout, egress=egress)
    if not verify_bytes(plugin_bytes, sig_bytes, trust_source):
        raise PermissionError(f"插件 {plugin_id} 签名校验失败（fail-closed 拒载）")

    # G1（time-of-check 后门防线）：下载内容 sha256 vs catalog 固化哈希。
    # CI 绿后作者改内容 → 此处发现即拒装（decision: hash_mismatch）。
    from .catalog_trust import check_download_hash, check_revocation

    hash_ok, hash_reason = check_download_hash(plugin_bytes, entry)
    if not hash_ok:
        raise PermissionError(f"插件 {plugin_id} 下载校验失败: {hash_reason}（fail-closed 拒装）")
    if hash_reason and "sha256_unknown" in hash_reason:
        LOGGER.info("插件 %s 存量无 sha256，跳过哈希校验: %s", plugin_id, hash_reason)

    # G2：吊销/弃用状态裁决——命中吊销禁安装（优先级最高）。入口已裁决一次，
    # 此处纵深复核 tombstone/条目级状态，避免跨源聚合后条目被替换。
    allowed, revocation_reason = check_revocation(
        entry,
        tombstones=tombstones,
        plugin_id=plugin_id,
    )
    if not allowed:
        raise PermissionError(f"插件 {plugin_id} 拒绝安装: {revocation_reason}")
    if revocation_reason:
        LOGGER.warning("插件 %s: %s", plugin_id, revocation_reason)

    dest_dir = Path(dest_root) / plugin_id
    if (dest_dir / "package.manifest.json").is_file():
        raise PermissionError(f"插件 {plugin_id} 已安装完整签名包，拒绝用旧式单文件目录覆盖")
    origin = _market_install_origin(catalog_url, trust_source)
    dest_dir.mkdir(parents=True, exist_ok=True)
    plugin_path = dest_dir / "plugin.py"
    plugin_path.write_bytes(plugin_bytes)
    (dest_dir / "plugin.py.sig").write_bytes(sig_bytes)
    # B01-003：可选下载创作者轨（creator.sig + creator.identity），保留作者归属信息。
    # 字段缺失时不影响安装（向后兼容）；下载失败仅告警，作者展示降级为不可用。
    extra_files: dict[str, bytes] = {}
    for field, filename in (
        ("creator_signature_file", "creator.sig"),
        ("creator_identity_file", "creator.identity"),
    ):
        rel = entry.get(field)
        if not rel:
            continue
        try:
            extra_files[filename] = fetch_resource(catalog_url, rel, timeout=timeout, egress=egress)
            (dest_dir / filename).write_bytes(extra_files[filename])
        except (FileNotFoundError, OSError) as exc:
            LOGGER.warning("创作者轨资源缺失，作者归属将不可用: %s（%s）", rel, exc)
    _write_install_meta(
        dest_dir,
        plugin_id=plugin_id,
        main_name="plugin.py",
        sig_name="plugin.py.sig",
        main_bytes=plugin_bytes,
        sig_bytes=sig_bytes,
        origin=origin,
        extra_files=extra_files or None,
    )
    listing_rel = entry.get("description_file")
    if listing_rel:
        try:
            (dest_dir / "listing.md").write_bytes(
                fetch_resource(catalog_url, listing_rel, timeout=timeout, egress=egress)
            )
        except (FileNotFoundError, OSError):
            pass  # listing 是可选增强，不影响安装
    return plugin_path


def _verify_manifest_installation(
    dest_dir: Path,
    package_id: str,
    package_type: str,
    trust_source: str,
) -> tuple[bool, str]:
    from ..i18n import _

    try:
        from .identity import public_key_bytes_from_pem
        from .package_manifest import verify_package

        verified = verify_package(
            dest_dir,
            maintainer_public_key=public_key_bytes_from_pem(trust_source),
            require_maintainer=True,
        )
        if (verified.package_id, verified.package_type) != (package_id, package_type):
            return False, _("签名包与已安装项目不匹配")
    except Exception as exc:  # noqa: BLE001
        return False, _("整包校验失败：{0}").format(exc)
    return True, "verified-package"


def verify_installed(dest_root: str | Path, plugin_id: str, trust_source: str) -> tuple[bool, str]:
    """Re-verify an already-installed plugin against the trust root.

    校验顺序：安装哈希（存在锁文件时）→ 签名。任一失败即 fail-closed。
    """
    dest_dir = Path(dest_root) / plugin_id
    if (dest_dir / "package.manifest.json").is_file():
        return _verify_manifest_installation(dest_dir, plugin_id, "plugin", trust_source)
    plugin_path = dest_dir / "plugin.py"
    sig_path = dest_dir / "plugin.py.sig"
    if not plugin_path.is_file() or not sig_path.is_file():
        return False, "插件或签名文件缺失"
    ok, meta_reason = _verify_install_meta(dest_dir, main_name="plugin.py")
    if not ok:
        return False, meta_reason
    ok = verify_bytes(plugin_path.read_bytes(), sig_path.read_bytes(), trust_source)
    return ok, "verified" if ok else "签名校验失败"


def download_template_and_verify(
    template_id: str,
    catalog_url: str,
    dest_root: str | Path,
    trust_source: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    egress: EgressBroker | None = None,
    expected_entry_sha256: str | None = None,
) -> Path:
    """Download a market template, verify its detached signature, and install it.

    Installs into ``dest_root/<template_id>/`` as ``template.yaml`` +
    ``template.yaml.sig`` (+ ``listing.md`` when present). Raises on a bad id,
    download failure, or a signature mismatch (fail-closed). Installed templates
    are discovered by ``TemplateCatalog`` via ``user_dirs``.
    """
    if not _TEMPLATE_ID_RE.match(template_id) or ".." in template_id:
        raise ValueError(f"非法模板 ID: {template_id}")
    cache = catalog_cache_path(Path(dest_root) / ".catalog-cache", catalog_url)
    content_digests: list[str] = []
    catalog = fetch_catalog_verified(
        catalog_url,
        trust_source,
        cache_path=cache,
        timeout=timeout,
        egress=egress,
        _record_content_sha256=content_digests.append,
    )
    # A bare catalog mapping carries no evidence of prior byte verification.
    content_sha256 = content_digests[0] if len(content_digests) == 1 else None
    entry = resolve_template_entry(catalog, template_id)
    _check_selected_entry(entry, expected_entry_sha256)
    # G2（P0-2）：模板同样执行吊销/墓碑裁决，与插件路径同口径。
    from .catalog_trust import check_revocation

    tombstones = catalog.get("tombstones")
    allowed, revocation_reason = check_revocation(
        entry,
        tombstones=tombstones,
        plugin_id=template_id,
    )
    if not allowed:
        raise PermissionError(f"模板 {template_id} 拒绝安装: {revocation_reason}（fail-closed 拒装）")
    if revocation_reason:
        LOGGER.warning("模板 %s: %s", template_id, revocation_reason)
    from .market_eligibility import require_catalog_compatibility

    require_catalog_compatibility(entry)
    if entry.get("package_manifest_file"):
        return _download_manifest_package(
            entry,
            catalog_url,
            Path(dest_root) / Path(*template_id.split("/")),
            trust_source,
            main_name="template.yaml",
            timeout=timeout,
            egress=egress,
            tombstones=tombstones,
            plugin_id=template_id,
            catalog_content_sha256=content_sha256,
        )
    template_bytes = fetch_resource(catalog_url, entry["template_file"], timeout=timeout, egress=egress)
    sig_bytes = fetch_resource(catalog_url, entry["signature_file"], timeout=timeout, egress=egress)
    if not verify_bytes(template_bytes, sig_bytes, trust_source):
        raise PermissionError(f"模板 {template_id} 签名校验失败（fail-closed 拒载）")

    dest_dir = Path(dest_root) / template_id
    if (dest_dir / "package.manifest.json").is_file():
        raise PermissionError(f"模板 {template_id} 已安装完整签名包，拒绝用旧式单文件目录覆盖")
    origin = _market_install_origin(catalog_url, trust_source)
    dest_dir.mkdir(parents=True, exist_ok=True)
    template_path = dest_dir / "template.yaml"
    template_path.write_bytes(template_bytes)
    (dest_dir / "template.yaml.sig").write_bytes(sig_bytes)
    _write_install_meta(
        dest_dir,
        plugin_id=template_id,
        main_name="template.yaml",
        sig_name="template.yaml.sig",
        main_bytes=template_bytes,
        sig_bytes=sig_bytes,
        origin=origin,
        catalog_content_sha256=content_sha256,
    )
    listing_rel = entry.get("description_file")
    if listing_rel:
        try:
            (dest_dir / "listing.md").write_bytes(
                fetch_resource(catalog_url, listing_rel, timeout=timeout, egress=egress)
            )
        except (FileNotFoundError, OSError):
            pass
    return template_path


def verify_installed_template(dest_root: str | Path, template_id: str, trust_source: str) -> tuple[bool, str]:
    """Re-verify an already-installed market template against the trust root."""
    dest_dir = Path(dest_root) / template_id
    if (dest_dir / "package.manifest.json").is_file():
        return _verify_manifest_installation(dest_dir, template_id, "template", trust_source)
    template_path = dest_dir / "template.yaml"
    sig_path = dest_dir / "template.yaml.sig"
    if not template_path.is_file() or not sig_path.is_file():
        return False, "模板或签名文件缺失"
    ok, meta_reason = _verify_install_meta(dest_dir, main_name="template.yaml")
    if not ok:
        return False, meta_reason
    ok = verify_bytes(template_path.read_bytes(), sig_path.read_bytes(), trust_source)
    return ok, "verified" if ok else "签名校验失败"


def verify_market_installation(
    dest_root: str | Path,
    package_id: str,
    *,
    template: bool,
    default_trust: str,
    default_sources: Sequence[str],
    configured_sources: Sequence[Mapping[str, Any]],
) -> tuple[bool, str]:
    """Verify offline with the installed origin, never a current catalog winner."""
    from ..i18n import _

    if not (_TEMPLATE_ID_RE if template else _ID_RE).fullmatch(package_id):
        return False, _("安装项目 ID 无效")
    verify = verify_installed_template if template else verify_installed
    unavailable = _("无法确认所用市场签名：请恢复原市场源及其公钥，或从可信市场重新安装。")
    receipt = Path(dest_root) / package_id / _INSTALL_META
    try:
        try:
            metadata = json.loads(receipt.read_text(encoding="utf-8"))
        except FileNotFoundError:
            metadata = {}
        if not isinstance(metadata, dict):
            return False, _("安装来源记录损坏")
        if "market_origin" not in metadata:
            # Old official installs can still prove their signature under the
            # default trusted key. Do not guess custom roots.
            ok, reason = verify(dest_root, package_id, default_trust)
            return (ok, reason) if ok else (False, unavailable)
        origin = metadata["market_origin"]
        if not isinstance(origin, dict) or not all(
            isinstance(origin.get(key), str) and re.fullmatch(r"[a-f0-9]{64}", origin[key])
            for key in ("catalog_sha256", "maintainer_sha256")
        ):
            return False, _("安装来源记录损坏")
        # Configured entries take precedence over implicit sources, including
        # disabled entries. The receipt can never specify a key or key path.
        configured = [
            item
            for item in configured_sources
            if _sha256(str(item.get("url") or "").strip().encode("utf-8")) == origin["catalog_sha256"]
        ]
        if configured:
            candidates = [
                (str(item.get("url") or "").strip(), str(item.get("trust") or "").strip() or default_trust)
                for item in configured
                if item.get("enabled", True)
            ]
        else:
            candidates = [
                (url, default_trust)
                for url in default_sources
                if url and _sha256(url.encode("utf-8")) == origin["catalog_sha256"]
            ]
        for url, trust in candidates:
            try:
                matches = _market_install_origin(url, trust) == origin
            except (ImportError, OSError, TypeError, ValueError):
                continue  # Removed/invalid configured key, not a signature failure.
            if matches:
                return verify(dest_root, package_id, trust)
        return False, unavailable
    except (ImportError, OSError, TypeError, ValueError):
        return False, _("无法读取或校验已安装项目的来源记录")
