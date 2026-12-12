"""本地插件加载器：发现、验签、静态预检、权限裁决、实例化并注册到 Registry。

从 plugins.py 迁出（P1-3 第四批）。契约见 plugin_contracts.py，预检见
plugin_preflight.py，注册表见 plugin_registry.py；本模块是加载路径的唯一实现。
"""
from __future__ import annotations

import hashlib
import importlib.util
import inspect
import logging
import os
import re
import threading
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..core.utils import utcnow
from ..security.egress import EgressBroker
from .plugin_contracts import (
    CORE_VERSION,
    MARKET_DIR_NAME,
    PLUGIN_API_VERSION,
    SUBPROCESS_ADAPTER_PLUGIN_TYPES,
    UI_PERMISSIONS,
    PluginContext,
    PluginMetadata,
    _normalize_schema_fields,
)
from .plugin_preflight import (
    _declared_creator_fingerprint,
    _decode_plugin_source,
    _permission_artifact_sha256,
    _permissions_from_metadata,
    _preflight_forbidden_patterns,
    _preflight_metadata,
    _resolve_plugin_permission_grant,
    _static_plugin_metadata,
)
from .plugin_registry import Registry
from .plugin_signature import (
    SIGNATURE_POLICY_STRICT,
    _verify_plugin_signature,
    verify_market_entry,
)
from .plugin_trust_prompt import TrustPrompter

LOGGER = logging.getLogger(__name__)

# 同一份已验证字节只编译一次。保留 mtime 不能让替换前的旧代码复活。
#
# ★ 2026-12-02 修：**这张表必须有上限**。键里带 ``mtime_ns`` 意味着「改一次插件就多一条」，
#   而且旧条目永远不会被再次命中、也不会被回收：实测一个文件改 50 版
#   ⇒ 残留 19 条（mtime 有碰撞），再加 200 个不同插件 ⇒ 219 条。而 ``serve`` /
#   ``worker`` 是**长跑进程**，每一条都带着已执行的模块对象（含它 import 的东西）
#   —— 这是真正的泄漏。同一仓其他缓存（`_SPEC_CACHE` / `_EXECUTABLE_CACHE` / DNS /
#   熔断器）都有 `_bound_fifo` 上限，只有这一张漏了。淘汰的是**最旧插入**的条目：
#   正在使用的模块在每次命中时重新插入尾部，所以不会被淘汰。
_PLUGIN_MODULE_CACHE: dict[tuple[Path, bytes], Any] = {}
_PLUGIN_CACHE_LOCK = threading.Lock()

#: 插件模块缓存上限。真实部署里并存的插件数远小于它；
#: 值取 128 是为了「开发时反复改插件」的场景也不会把旧版本全部温存。
_PLUGIN_MODULE_CACHE_MAX_ENTRIES = 128


_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.IGNORECASE | re.ASCII)


def _require_scoped_domains(domains: tuple[str, ...]) -> None:
    for domain in domains:
        normalized = str(domain).strip().removesuffix(".")
        try:
            host = normalized.encode("idna").decode("ascii")
        except UnicodeError:
            host = ""
        labels = host.split(".")
        if len(labels) < 2 or len(host) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in labels):
            raise PermissionError(
                f"插件 network 域名为宽泛或非法形态，拒绝加载: {domain!r}"
                "（域名须为可解析主机名，如 api.example.com）"
            )


def _metadata(module: Any, path: Path) -> PluginMetadata:
    value = getattr(module, "PLUGIN_METADATA", None)
    if value is None:
        # B02-025：市场插件统一入口名 plugin.py，path.stem 全是 "plugin" 无法区分；
        # legacy 回退用父目录名（插件 id）。单文件插件（<name>.py）保持 path.stem。
        legacy_name = path.parent.name if path.name == "plugin.py" else path.stem
        return PluginMetadata(legacy_name, description="legacy plugin")
    if isinstance(value, PluginMetadata):
        result = value
    elif isinstance(value, dict):
        result = PluginMetadata(**value)
    else:
        raise TypeError(f"PLUGIN_METADATA必须是PluginMetadata或字典: {path}")
    # Phase 1（B1）：execution_mode 枚举归一化 + dependencies/input_files 类型归一
    result = _normalize_schema_fields(result, path)
    # Phase 3（B2）：契约形态静态判定（顶层 handle → 契约 2；仅 register → 契约 1）
    # 放在归一化之后（归一化重建对象会丢字段）
    try:
        from dataclasses import replace

        from .plugin_router import detect_contract_shape

        result = replace(
            result,
            contract_shape=detect_contract_shape(path.read_text(encoding="utf-8")),
        )
    except OSError:
        pass
    if result.api_version != PLUGIN_API_VERSION:
        raise RuntimeError(f"插件API版本不兼容: {path} 需要{result.api_version}，当前为{PLUGIN_API_VERSION}")
    if not result.name.strip():
        raise ValueError(f"插件名称不能为空: {path}")
    if _version(result.min_core_version) > _version(CORE_VERSION):
        raise RuntimeError(f"Plugin {result.name} requires OmniCrawler >= {result.min_core_version}")
    if result.max_core_version and _version(result.max_core_version) < _version(CORE_VERSION):
        raise RuntimeError(f"Plugin {result.name} supports OmniCrawler <= {result.max_core_version}")
    return result

def _version(value: str) -> tuple[int, ...]:
    parts = []
    for token in value.split("."):
        digits = "".join(char for char in token if char.isdigit())
        parts.append(int(digits or 0))
    return tuple(parts)

def load_local_plugins(
    registry: Registry,
    paths: list[str],
    root: Path,
    *,
    allow_external_paths: bool = False,
    # B01-009：fail_open 指「单个插件加载/回调失败时容错跳过继续」，非安全 fail-open。
    fail_open: bool = False,
    approved_permissions: tuple[str, ...] = (),
    permission_grants: dict[str, Any] | None = None,
    enabled_market_plugins: set[str] | None = None,
    ast_allowed_patterns: tuple[str, ...] = (),
    signature_policy: str = SIGNATURE_POLICY_STRICT,
    trust_prompter: TrustPrompter | None = None,
    config: AppConfig | None = None,
    egress: EgressBroker | None = None,
    for_task: bool = False,
) -> None:
    """加载本地插件。

    ``signature_policy`` 默认 strict（B01-004：安全门默认最严，放松必须显式声明）；
    测试/开发用途需放宽时显式传 developer。
    """
    root = root.resolve()
    expanded: list[str] = []
    for value in paths:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = (root / value).resolve()
        if not candidate.exists():
            # 配置的插件路径不存在：记为非致命提示并跳过，不抛异常。
            # 这样零配置默认路径（如尚未创建的 plugins_installed/）不会使加载崩溃，
            # 同时用户手滑写错的路径仍有可见记录（fail_open 语义对此类情况同样适用）。
            registry.record_error(str(value), "skipped: 路径不存在", level="skipped")
            LOGGER.debug("跳过不存在的插件路径: %s", value)
            continue
        if candidate.is_dir():
            # 目录模式：递归加载目录下插件（如 plugins_installed）。
            # B01-005（D9）：只认规范布局入口 plugin.py；辅助模块（helpers.py 等）交给
            # 插件自己 import，游离 .py（conftest.py/test_*.py/编辑器临时文件）不当作插件，
            # 记为 error 跳过——避免单文件残留打挂整批加载。
            entries: list[Path] = []
            stray: list[str] = []
            walk_errors: list[OSError] = []
            for directory, dirnames, filenames in os.walk(
                candidate, topdown=True, onerror=walk_errors.append, followlinks=False
            ):
                dirnames[:] = sorted(name for name in dirnames if name != "__pycache__")
                base = Path(directory)
                for filename in sorted(filenames):
                    if not filename.endswith(".py"):
                        continue
                    path = base / filename
                    if filename == "plugin.py":
                        entries.append(path)
                    elif "tests" not in path.relative_to(candidate).parts:
                        stray.append(str(path))
            expanded.extend(str(path) for path in entries)
            for error in walk_errors:
                registry.record_error(
                    str(getattr(error, "filename", None) or candidate),
                    f"{type(error).__name__}: {error}",
                )
            if walk_errors and not fail_open:
                raise walk_errors[0]
            if stray:
                LOGGER.warning(
                    "目录模式忽略非入口 .py 文件（辅助模块请由插件自行 import，游离文件请移出插件目录）: %s",
                    ", ".join(stray[:10]),
                )
            continue
        expanded.append(value)
    from .plugin_selection import TaskPlugins

    task = TaskPlugins(config, verify_market_entry) if for_task and config is not None else None
    guards = task.required_guards() if task else set()
    for index, value in enumerate(expanded):
        scope = ""
        plugin_id = ""
        entry = Path(value)
        if task is not None and entry.name == "plugin.py" and entry.parent.parent == task.root:
            plugin_id = entry.parent.name
            if entry.resolve() != entry:
                raise PermissionError(f"市场插件入口路径已重定向: {plugin_id}")
            scope = task.scope(plugin_id, entry)
            if scope == "disabled":
                continue
            registry.task_plugins[plugin_id] = {
                "selection": scope, "references": sorted(task.references.get(plugin_id, ())),
                "registration": "not_requested",
            }
            if scope == "unused":
                continue
        try:
            with registry.registration() as stage:
                _load_local_plugin(
                    stage, value, root, index, allow_external_paths, approved_permissions,
                    permission_grants, enabled_market_plugins, len(expanded) == 1,
                    ast_allowed_patterns, signature_policy, trust_prompter, config, egress,
                )
                if plugin_id:
                    added = stage.plugins[len(registry.plugins):]
                    if len(added) != 1 or added[0].name != plugin_id:
                        raise ValueError(f"市场插件注册身份不匹配: {plugin_id}")
                    if plugin_id in guards and "hook" not in added[0].plugin_types:
                        raise ValueError(f"已启用的自动钩子缺失: {plugin_id}")
                    if scope == "optional" and "hook" in added[0].plugin_types:
                        scope = "automatic"
                    guards.discard(plugin_id)
                    stage.task_plugins[plugin_id].update(registration="registered", version=added[0].version)
        except Exception as exc:
            if scope == "optional":
                reason = "E_PERMISSION" if isinstance(exc, PermissionError) else "exporter_unavailable"
                registry.task_plugins[plugin_id].update(registration="refused", reason=reason)
                registry.record_error(plugin_id, f"{reason}: 可选附加导出器未通过加载检查")
                continue
            if not fail_open or scope in {"automatic", "required"}:
                raise
            registry.record_error(str(value), f"{type(exc).__name__}: {exc}")
    if guards:
        raise RuntimeError("已启用的自动钩子未安装或未注册: " + ", ".join(sorted(guards)))

def _load_local_plugin(
    registry: Registry,
    value: str,
    root: Path,
    index: int,
    allow_external_paths: bool,
    approved_permissions: tuple[str, ...],
    permission_grants: dict[str, Any] | None,
    enabled_market_plugins: set[str] | None,
    allow_legacy_permissions: bool,
    ast_allowed_patterns: tuple[str, ...],
    signature_policy: str,
    trust_prompter: TrustPrompter | None,
    config: AppConfig | None,
    egress: EgressBroker | None,
) -> None:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = (root / path).resolve()
    if not path.is_file() or path.suffix != ".py":
        raise FileNotFoundError(f"插件文件不存在或不是.py文件: {path}")
    path = path.resolve()
    if not allow_external_paths and root not in path.parents:
        raise PermissionError(f"默认禁止加载项目目录之外的插件: {path}")

    # ── 全链路共用同一份字节：预检 / 验签 / 执行全部基于本次读取（S49）。
    #    此后不再对磁盘做第二次读取，杜绝"验签读 A、执行读 B"的 TOCTOU 窗口。
    plugin_bytes = path.read_bytes()
    source = _decode_plugin_source(path, plugin_bytes)

    # 市场来源判定：规范安装位置 = <项目根>/<市场目录名>/<插件id>/plugin.py。
    # P9-B3（B01-006）：改为祖先判定——market 段必须是 root 之后的第一段
    # （resolve 后无 ../ 逃逸），后续层级任意嵌套都算市场插件；
    # 同时保留防伪造：任何把 plugins_installed 藏在更里层/别处的路径都不算。
    try:
        relative_parts = path.relative_to(root).parts
    except ValueError:
        is_market = False
    else:
        is_market = bool(relative_parts) and relative_parts[0] == MARKET_DIR_NAME

    preflight_metadata = _preflight_metadata(path, source)
    requested = _permissions_from_metadata(path, preflight_metadata)
    plugin_id = str(
        preflight_metadata.get("name")
        or (path.parent.name if path.name == "plugin.py" else path.stem)
    )
    if is_market and enabled_market_plugins is not None and plugin_id not in enabled_market_plugins:
        registry.record_error(
            str(path), f"skipped: 市场插件 {plugin_id} 未在当前项目启用", level="skipped"
        )
        return
    version = str(preflight_metadata.get("version") or "0.0.0")
    artifact_sha256 = _permission_artifact_sha256(path, plugin_bytes)
    creator_fingerprint = _declared_creator_fingerprint(path)
    approved = _resolve_plugin_permission_grant(
        plugin_id=plugin_id,
        version=version,
        artifact_sha256=artifact_sha256,
        creator_fingerprint=creator_fingerprint,
        permission_grants=permission_grants,
    )
    if not approved and approved_permissions:
        if allow_legacy_permissions and permission_grants is None:
            LOGGER.warning(
                "插件 %s 使用旧版全局 approved_permissions；请迁移到 permission_grants",
                plugin_id,
            )
            approved = {str(item).casefold() for item in approved_permissions}
        elif requested:
            raise PermissionError(
                "检测到旧版全局 approved_permissions，但当前启用了多个插件；"
                "为防止权限横向复用，请改用 plugins.permission_grants"
            )
    if not is_market:
        # 本地原生 UI 是高信任兼容能力；其余权限仍必须绑定到当前插件授权。
        approved |= UI_PERMISSIONS
    denied = requested - approved
    if denied:
        raise PermissionError(
            f"Plugin permissions were not approved for {plugin_id}: "
            f"{', '.join(sorted(denied))}; artifact_sha256={artifact_sha256}; file={path}"
        )
    network_imports, dangerous_patterns = _preflight_forbidden_patterns(
        path, source, allowed=set(ast_allowed_patterns)
    )
    if network_imports:
        raise PermissionError(
            "插件不得直接导入网络客户端；请声明network权限、domains，并使用"
            f"PluginContext.network: {', '.join(sorted(network_imports))}"
        )
    if dangerous_patterns:
        raise PermissionError(
            "插件包含禁止的危险调用/导入: "
            f"{', '.join(sorted(dangerous_patterns))}；如确属需要，请在配置 "
            "plugins.ast_allowed_patterns 中显式声明豁免"
        )
    # ---- D4.1：入口 AST 的「逃逸原语」面（方案 Phase 2a，OS 沙箱之外的第二道）----
    #
    # 上面的 `_preflight_forbidden_patterns` 管的是**危险调用**（subprocess /
    # network / eval 族）；这一条只管**逃逸原语**：`__class__` / `__subclasses__`
    # 这类魔法属性链，以及 `__import__(动态)` / `importlib.import_module(动态)`。
    # 两者互补：前者答「这段代码会不会干坏事」，后者答「这段代码能不能爬出沙箱」。
    #
    # ★ 实测（2026-11-29）：`plugin_defense.validate_entry_ast` 从 2026-09 起
    # 就写好并有 3 条单测，但**全仓零调用** —— 单测测的是「函数算得对不对」，
    # 测不到「有没有人用它」。这一段就是把那条防线真正接到加载路径上。
    from .plugin_defense import validate_entry_ast  # noqa: PLC0415 - 叶子模块，避免加载链常驻

    escape_violations = validate_entry_ast(source)
    if escape_violations:
        raise PermissionError(
            f"插件入口含沙箱逃逸原语（{plugin_id}）: "
            + "；".join(escape_violations)
        )

    decision = _verify_plugin_signature(
        path,
        config,
        signature_policy=signature_policy,
        trust_prompter=trust_prompter,
        plugin_bytes=plugin_bytes,
        is_market=is_market,
    )

    verified_market_package = False
    if is_market:
        from .market_eligibility import require_installed_plugin_compatibility

        verified_market_package = require_installed_plugin_compatibility(
            path.parent, package_id=plugin_id, version=version, entry_bytes=plugin_bytes,
            maintainer_key=getattr(decision, "maintainer_public_key", None),
        )

    # ---- Phase 2a B4：运行模式路由分流（验签后、执行前）----
    # 契约 2（handle）+ subprocess 模式 → 注册子进程适配器工厂，不在主进程 exec。
    # 契约 1（register）无法 subprocess（无宿主注册面）→ 走既有 in_process 路径。
    #
    # ★ 2026-11-27：契约 1 的 `execution_mode` 必须是 `in_process`（见下方 derivation），
    #   否则 `decide_route` 会直接返回 subprocess 分支，批准矩阵从未对契约 1 求值。
    from . import plugin_router
    from .plugin_subprocess_adapter import (
        CONTRACT2_HOOK_EVENTS,
        SubprocessAuthProviderAdapter,
        SubprocessExporterAdapter,
        SubprocessFetcherAdapter,
        SubprocessHookAdapter,
        SubprocessProcessorAdapter,
        SubprocessResourceProviderAdapter,
        SubprocessSourceAdapter,
        SubprocessTransformerAdapter,
        SubprocessViewAdapter,
        _SubprocessSessionHost,
    )

    contract_shape = plugin_router.detect_contract_shape(source)
    static_meta = _static_plugin_metadata(path, source) if contract_shape == 2 else None
    # ★ 2026-11-27：契约 1 **没有宿主注册面**，物理上只能在主进程执行，
    #   所以它的 `execution_mode` 必须是 `in_process`（而不是默认的 `subprocess`）。
    #   旧实现一律填 `"subprocess"`，导致 `decide_route` 直接返回 subprocess 分支，
    #   批准矩阵从未对契约 1 求值过 —— 这正是审批门「有代码没接线」的起点。
    if static_meta is not None:
        from .market_eligibility import require_catalog_compatibility

        limits = [f">={static_meta.min_core_version}"]
        if static_meta.max_core_version:
            limits.append(f"<={static_meta.max_core_version}")
        require_catalog_compatibility({"compatible_core": ",".join(limits)})
        execution_mode = static_meta.execution_mode
    elif contract_shape == 1:
        execution_mode = "in_process"
    else:
        execution_mode = "subprocess"
    plugins_section = config.section("plugins") if config is not None else {}
    backend_cfg, _escape = plugin_router.resolve_runtime_backend(plugins_section)
    allowlist_entry: dict[str, Any] | None = None
    plugin_id = static_meta.name if static_meta is not None else plugin_id
    if backend_cfg == plugin_router.RUNTIME_BACKEND_AUTO:
        for entry in plugins_section.get("in_process_allowlist", []):
            if isinstance(entry, dict) and entry.get("plugin_id") == plugin_id:
                allowlist_entry = entry
                break
    route = plugin_router.decide_route(
        execution_mode=execution_mode,
        runtime_backend=backend_cfg,
        allowlist_entry=allowlist_entry,
        maintainer_signed=(
            decision.level.name == "MaintainerSigned" if decision is not None else False
        ),
        contract_version=contract_shape,
        approver=None,  # 加载器无头：in_process 申请 fail-closed 降级
    )

    # A-P2-4：in_process 仅限显式信任本地目录；不在清单内一律 fail-closed 降级 subprocess。
    trusted_dirs = plugin_router.trusted_local_dirs(plugins_section)
    if route.backend == "in_process" and not plugin_router.is_under_local_trusted_dir(path, trusted_dirs):
        LOGGER.warning(
            "in_process 仅限 plugins.trusted_local_dirs 显式信任目录；降级 subprocess: %s",
            path,
        )
        route = plugin_router.RouteDecision(
            "subprocess",
            "插件不在信任本地目录清单内，fail-closed 降级 subprocess",
            route.tier,
        )

    # ---- H1：隔离率打点（2026-11-29 接线）----
    #
    # ``security_metrics.SecurityMetrics`` 此前零实例化：``isolation_ratio()``
    # 恒为 None，而文档把它当作「沙箱健康度」的判据。这里在**裁决终态**处计数
    # （而不是在某个中间分支），保证「一个插件一次加载只算一次」。
    from .plugin_defense import safe_metric  # noqa: PLC0415 - 叶子模块

    safe_metric(
        "isolation_subprocess_total" if route.backend == "subprocess" else "isolation_in_process_total"
    )

    # A-P2-4：逃生开关（legacy_in_process 全局回退）命中时落显著审计台账 + 横幅告警。
    if "legacy_in_process" in route.reason:
        # ★ 走统一入口：它会自己加锁并维持台账上限（2026-12-03）。
        registry.record_escape_hatch({
            "plugin_id": plugin_id,
            "path": str(path),
            "backend": route.backend,
            "reason": route.reason,
            "at": utcnow(),
        })
        LOGGER.warning(
            "⚠ 逃生开关审计：插件经 legacy_in_process 全局回退在主进程执行 "
            "(plugin=%s, file=%s)；仅限受信开发环境，生产环境请改用 subprocess + 验签。",
            plugin_id, path,
        )

    # ★ 设计判据（2026-11-27 定稿）：
    #   `decide_route` 的 in_process 档位矩阵（T1/T2/T3）**判定的是"能否隔离"，
    #   而契约 1 物理上不能隔离** —— 所以对契约 1 来说，"路由到 subprocess" 不等于
    #   "拒绝加载"，而是"没有隔离可用"。硬拒会把**所有**已验签信任的契约 1 插件
    #   一起拒掉（实测 5 条既有用例全红），那不是修补而是破坏。
    #
    #   真正缺的是：**这条路径此前完全静默**。合入的判据是「不再静默」：
    #     · MaintainerSigned / CreatorTrusted（显式信任） ⇒ 正常放行，不额外告警
    #       （严格模式下的验签已经就是那道批准）；
    #     · 其余（developer 模式放行、或经信任询问器 LOAD_ONCE 的未信任创作者）
    #       ⇒ **落审计台账 + 显著告警**，让"在主进程执行"这件事可被追查。
    if contract_shape == 1 and route.backend != "in_process":
        _explicitly_trusted = decision is not None and decision.level.name in (
            "MaintainerSigned",
            "CreatorTrusted",
        )
        if not _explicitly_trusted:
            registry.record_escape_hatch({
                "plugin_id": plugin_id,
                "path": str(path),
                "backend": "in_process",
                "reason": (
                    "契约 1 在主进程执行，但路由裁决不是 in_process"
                    f"（{route.reason}）"
                ),
                "tier": route.tier or "",
                "trust_level": decision.level.name if decision is not None else "unverified",
                "at": utcnow(),
            })
            LOGGER.warning(
                "⚠ 契约 1 在主进程执行，且未经显式信任（trust=%s, tier=%s, file=%s）。"
                "契约 1 没有宿主注册面、无法隔离到子进程；请确认该插件来源可信，"
                "或改用契约 2（handle(operation, payload)）走子进程沙箱。",
                decision.level.name if decision is not None else "unverified",
                route.tier or "（未分类）",
                path,
            )


    if route.backend == "subprocess" and contract_shape == 2:
        LOGGER.info("契约 2 插件走子进程沙箱: %s（%s）", path, route.reason)
        # Phase 2b：配额与 egress_policy 从 plugins 配置节解析（daily 配额按
        # plugin_id 配置；egress_policy 个人 prompt 默认 / 企业 block）
        from .plugin_broker import validate_required_capabilities
        from .plugin_quota import DailyNetworkQuota

        validate_required_capabilities(
            dict(static_meta.required_capabilities) if static_meta is not None else {}
        )

        quota_rules = plugins_section.get("network_daily_quota", {}) or {}
        daily_quota: DailyNetworkQuota | None = None
        if isinstance(quota_rules, dict) and quota_rules.get(plugin_id):
            daily_quota = DailyNetworkQuota({plugin_id: quota_rules[plugin_id]})
        egress_policy = str(plugins_section.get("egress_policy", "prompt")).strip() or "prompt"

        # ---- 契约 2 能力绑定（2026-12-05）----
        #
        # ★ 此前 host 只收到 permissions/input_files/config/timeout/quota/policy，
        #   而 CapabilityBroker 的 network_client / secrets_allowlist /
        #   secret_resolver / audit_hook / dataset_reader **全部缺省** ⇒
        #   契约 2 插件声明了 network:scoped 也只会拿到
        #   「E_PERMISSION: 会话未授予网络能力」，声明了 secrets:read 也只会拿到
        #   「E_INTERNAL: 宿主未提供密钥解析器」。文档承诺过、实际拿不到。
        #
        # 这里按**声明**绑定，不无脑全给：
        declared_permissions = {
            str(p).casefold() for p in (static_meta.permissions if static_meta else ())
        }

        # ① network.fetch —— 必须同时满足「声明 network:scoped」与「domains 非空」。
        #    缺 domains 时**不建**客户端：broker 以 E_PERMISSION 拒绝，
        #    而不是让插件拿一个空域名 capability 出网。
        network_client: Any | None = None
        if "network:scoped" in declared_permissions and static_meta is not None and static_meta.domains:
            if config is None or egress is None:
                raise RuntimeError(
                    f"契约 2 插件 {plugin_id} 声明 network:scoped，但加载入口没有 Egress Broker；"
                    "网络能力只能由带 Egress Broker 的运行时授予"
                )
            # 与契约 1 同一套机械收紧（不复制判据，只复用同一段逻辑）：
            # ① 域名必须是可解析主机形态；② maximum_requests 取插件声明与配置上限的较小值。
            _require_scoped_domains(static_meta.domains)
            from .plugin_runtime import PluginNetworkClient

            declared = int(static_meta.resource_limits.get("maximum_requests", 0) or 0)
            configured = 0
            egress_section = config.section("egress") or {}
            try:
                configured = int(egress_section.get("maximum_requests", 0) or 0)
            except (TypeError, ValueError):
                configured = 0
            if declared > 0 and configured > 0:
                maximum = min(declared, configured)
            else:
                maximum = declared or configured
            capability = egress.issue_capability(
                static_meta.name,
                domains=tuple(static_meta.domains),
                purposes=("plugin",),
                maximum_requests=maximum,
            )
            release = ExitStack()
            release.callback(egress.revoke_capability, capability)
            registry.track_resource(release)
            # ★ 不变式（钉死）：插件**永远**没有直连 socket 的路径。
            #   network.fetch 只经 CapabilityBroker._cap_network_fetch →
            #   PluginNetworkClient.fetch → egress.request(capability=...)，
            #   并叠加 DailyNetworkQuota。子进程侧 socket/subprocess 模块
            #   另由 plugin_subprocess.strip_banned_modules 裁掉。
            #   任何「给插件一个真实 network client 句柄」的想法都会绕过
            #   capability 与日配额 —— 不要做。
            network_client = PluginNetworkClient(config, egress, capability)

        # ② secrets —— 白名单来自 manifest 的 secrets 字段（无声明 ⇒ 空 ⇒ 全部 E_PERMISSION）。
        secrets_allowlist = tuple(static_meta.secrets) if static_meta is not None else ()

        def _secret_resolver(ref: str) -> str | None:
            """宿主侧解析密钥引用；缺失返回 None（broker 映射 E_RESOURCE）。

            ★ 只记 ref 与异常类型，**绝不记值**（明文不落日志）。
            """
            from ..core.credentials import get_secret

            try:
                return get_secret(ref)
            except Exception as exc:  # noqa: BLE001 - 缺密钥是常态，按不可读处理
                LOGGER.info(
                    "插件密钥引用不可读（按未配置处理）: plugin=%s ref=%s error=%s",
                    plugin_id, ref, type(exc).__name__,
                )
                return None

        # ③ artifacts.read —— 只在声明 artifacts:read 时构造只读 DatasetReader。
        dataset_reader: Any | None = None
        if "artifacts:read" in declared_permissions and config is not None:
            from ..sdk.data import DatasetReader

            dataset_reader = DatasetReader(config.workspace)

        # ④ 审计钩子 —— 适配 state.add_audit_event 的真实签名。
        #    run_id 在加载期为 ""，而 StateStore._RUN_ID_RE 要求 1–80 个安全字符
        #    （空串会抛），故必须用 run_id or None 转 None（_require_run_id 对 None 放行，
        #    audit_events.run_id 列可为 NULL）。state/run_id 在**调用时**从 host 取：
        #    它们由适配器在 run 生命周期内绑定。
        audit_box: dict[str, Any] = {}

        def _audit_hook(action: str, details: dict[str, Any]) -> None:
            host_ref = audit_box.get("host")
            state = getattr(host_ref, "_state_store", None) if host_ref is not None else None
            if state is None or not hasattr(state, "add_audit_event"):
                # 审计不可静默：没有落点时至少 warning 一次（每会话一次）。
                if not audit_box.get("warned"):
                    audit_box["warned"] = True
                    LOGGER.warning(
                        "插件能力调用未入审计链（宿主未绑定 StateStore）: plugin=%s action=%s",
                        plugin_id, action,
                    )
                return
            try:
                state.add_audit_event(
                    action,
                    run_id=(getattr(host_ref, "_run_id", "") or None),
                    actor=f"plugin:{plugin_id}",
                    details=details,
                )
            except Exception as exc:  # noqa: BLE001 - 审计写失败不阻断能力调用
                # ★ 不把 details 原样打进日志（可能含敏感值）；只记异常类型与 action。
                LOGGER.warning(
                    "插件审计写入失败（不阻断能力调用）: plugin=%s action=%s error=%s",
                    plugin_id, action, type(exc).__name__,
                )

        # ⑤ 依赖根 —— 解析失败/逃逸即**加载期 fail-closed 拒载**（不是 warning）。
        from .plugin_dep_roots import resolve_dependency_roots

        dep_roots = resolve_dependency_roots(static_meta.dependencies if static_meta else ())
        if not dep_roots.ok:
            raise RuntimeError(
                f"插件 {plugin_id} 声明的依赖无法提供（{dep_roots.reason()}）；"
                "契约 2 子进程只可使用宿主验证过的普通 Python 依赖，"
                f"故加载期拒绝: file={path}"
            )

        from ..core.plugin_record_batch import BatchProducer

        batch_producer = None
        if (static_meta is not None and static_meta.record_batch_v1 and not declared_permissions
                and signature_policy == SIGNATURE_POLICY_STRICT and decision is not None
                and decision.level.name in {"MaintainerSigned", "CreatorTrusted"}
                # Dual-role XML additionally requires a creator-authenticated entry.
                and (static_meta.plugin_types == ("processor",) or verified_market_package
                     or decision.level.name == "CreatorTrusted")
                and decision.verified_bytes is not None and decision.verified_bytes == plugin_bytes):
            from hashlib import sha256
            batch_producer = BatchProducer(plugin_id, static_meta.version, sha256(plugin_bytes).hexdigest(),
                                           static_meta.record_batch_v1)
        host = _SubprocessSessionHost(
            path.parent,
            path.stem if path.name != "plugin.py" else "plugin",
            permissions=declared_permissions,
            input_files=tuple(static_meta.input_files) if static_meta else (),
            config=config,
            timeout_seconds=float(plugins_section.get("subprocess_timeout_seconds", 30)),
            verified_bytes=(
                decision.verified_bytes if decision is not None and decision.verified_bytes else None
            ),
            plugin_id=plugin_id,
            batch_producer=batch_producer,
            plugin_author_fingerprint=creator_fingerprint or "local",
            plugin_state_schema=(static_meta.state_schema_version if static_meta else 1),
            daily_quota=daily_quota,
            egress_policy=egress_policy,
            network_client=network_client,
            secrets_allowlist=secrets_allowlist,
            secret_resolver=_secret_resolver if secrets_allowlist else None,
            dataset_reader=dataset_reader,
            audit_hook=_audit_hook,
            dependency_roots=dep_roots.roots,
        )
        audit_box["host"] = host
        registry.track_resource(host)
        # 按 plugin_types 注册对应槽位的适配器工厂（缺省按 source 处理）。
        # 只对已经具备契约 2 adapter 的类型接线；其余官方预留类型给出明确诊断，
        # 避免“元数据声明成功”等同于“运行时已经支持”。
        plugin_types = static_meta.plugin_types if static_meta else ()
        # ★ 2026-12-05（B2-2）：缺 plugin_types 时**不再静默**按 source 注册。
        #   实测 16 个已发布插件的 manifest 没有 plugin_types，宿主按缺省
        #   ("source",) 给它们发 source.seed —— 而其中抽查的 6 个**没有一个**
        #   在 handle() 里认 source.seed。缺省值把「manifest 漏了一个字段」
        #   变成了「宿主给插件发一个它不认的操作」。
        #
        #   取舍（写清楚，便于日后复议）：**warning + 记账，不 fail-closed 拒载**。
        #   拒载会让这 16 个插件彻底装不上，而它们的 handle 本身是好的（只是
        #   manifest 漏了字段）；warning + record_error 让问题在加载期就可见、
        #   可查（registry.plugin_errors 会被 GUI 展示），同时不阻断功能。
        #   真正的行为修正由适配器侧完成：不认该操作时抛 E_CONTRACT，不再静默零产出。
        if plugin_types:
            effective_types = tuple(plugin_types)
        else:
            effective_types = ("source",)
            missing_types_message = (
                "契约 2 插件未声明 plugin_types，按缺省 source 注册；"
                "宿主会给它发 source.seed —— 若 handle() 没有该分支，"
                "运行期会以 E_CONTRACT 显式报错（此前是静默零产出）。"
                f"file={path}"
            )
            LOGGER.warning("%s", missing_types_message)
            registry.record_error(str(path), missing_types_message)
        if "source" in effective_types:
            registry.sources[plugin_id] = lambda cfg, _h=host: SubprocessSourceAdapter(_h, cfg)
        if "fetcher" in effective_types:
            registry.fetchers[plugin_id] = lambda cfg, _h=host: SubprocessFetcherAdapter(_h, cfg)
        if "processor" in effective_types:
            registry.processors[plugin_id] = (
                lambda cfg, options=None, _h=host: SubprocessProcessorAdapter(_h, cfg, options)
            )
        if "parser" in effective_types:
            registry.parsers[plugin_id] = (
                lambda cfg, options=None, _h=host: SubprocessProcessorAdapter(
                    _h, cfg, options, operation="parser.process"
                )
            )
        if "extractor" in effective_types:
            registry.extractors[plugin_id] = (
                lambda cfg, options=None, _h=host: SubprocessProcessorAdapter(
                    _h, cfg, options, operation="extractor.process"
                )
            )
        if "auth_provider" in effective_types:
            registry.auth_providers[plugin_id] = (
                lambda cfg, options=None, _h=host: SubprocessAuthProviderAdapter(_h, cfg, options)
            )
        if "transformer" in effective_types:
            registry.transformers[plugin_id] = (
                lambda cfg, options=None, _h=host: SubprocessTransformerAdapter(_h, cfg, options)
            )
        if "exporter" in effective_types:
            registry.exporters[plugin_id] = SubprocessExporterAdapter(host)
        if "hook" in effective_types:
            hook_adapter = SubprocessHookAdapter(host)
            events = static_meta.hook_events if static_meta is not None else None
            for event in (events if events is not None else CONTRACT2_HOOK_EVENTS):
                registry.register_hook(event, hook_adapter.callback(event))
        if "resource_provider" in effective_types:
            registry.resource_providers[plugin_id] = SubprocessResourceProviderAdapter(host)
        if "view" in effective_types:
            registry.declarative_views[plugin_id] = SubprocessViewAdapter(host)
        unsupported_types = set(effective_types) - SUBPROCESS_ADAPTER_PLUGIN_TYPES
        if unsupported_types:
            message = (
                "契约 2 插件声明了当前尚未接入 subprocess adapter 的扩展点: "
                f"{sorted(unsupported_types)}"
            )
            LOGGER.warning("%s; file=%s", message, path)
            # ★ 走统一入口：它会自己加锁并维持台账上限（不要再外面套 _error_lock，
            #   那是非可重入锁，会自死锁）。
            registry.record_error(str(path), message)
        registry.plugins.append(
            static_meta if static_meta is not None else PluginMetadata(plugin_id, description="contract-2 subprocess plugin")
        )
        return

    LOGGER.warning(
        "Loading trusted local plugin in the main process: %s. "
        "Do not use plugins.paths for untrusted code; signed subprocess plugins are the target migration path.",
        path,
    )
    name = f"omnicrawler_user_plugin_{index}_{path.stem}"
    mtime_key = (path, hashlib.sha256(plugin_bytes).digest())
    with _PLUGIN_CACHE_LOCK:
        cached = _PLUGIN_MODULE_CACHE.pop(mtime_key, None)
        if cached is not None:
            # S2.5.41：缓存命中——复用已执行模块，跳过重复编译。
            # ★ `pop` + 重新插入：命中的条目移到尾部，于是 FIFO 淘汰的永远是
            #   「最久没被用到」的那一条，而不会把正在的模块淘掉。
            _PLUGIN_MODULE_CACHE[mtime_key] = cached
            module = cached
        else:
            spec = importlib.util.spec_from_file_location(name, path)
            if not spec or not spec.loader:
                raise ImportError(f"无法加载插件: {path}")
            module = importlib.util.module_from_spec(spec)
            # 执行**通过验签的那一份字节**（decision.verified_bytes），而非重新读盘。
            # developer 策略下验签可能未执行（decision 为 None 或 verified_bytes 为空），
            # 此时回退到本次已读的 plugin_bytes——同样是单次读取的内容。
            exec_bytes = (
                decision.verified_bytes if decision is not None and decision.verified_bytes else plugin_bytes
            )
            code = compile(_decode_plugin_source(path, exec_bytes), str(path), "exec")
            exec(code, module.__dict__)
            _PLUGIN_MODULE_CACHE[mtime_key] = module
            # ★ 淘汰最旧插入的条目（与 `_bound_fifo` 同一语义）。
            while len(_PLUGIN_MODULE_CACHE) > _PLUGIN_MODULE_CACHE_MAX_ENTRIES:
                _PLUGIN_MODULE_CACHE.pop(next(iter(_PLUGIN_MODULE_CACHE)), None)
    register = getattr(module, "register", None)
    if not callable(register):
        raise TypeError(f"插件必须提供register(registry)函数: {path}")
    metadata = _metadata(module, path)
    # S1.3.7：运行时权限必须是静态字面量审批集的子集——动态计算/拼接的
    # metadata 无法绕过权限门（其静态预检结果为空，任何运行时权限即越界）。
    live_permissions = {item.casefold() for item in metadata.permissions}
    if live_permissions - requested:
        raise PermissionError(
            "插件声明了静态审批之外的权限（PLUGIN_METADATA 必须为字面量，"
            f"不支持动态计算）: {', '.join(sorted(live_permissions - requested))}; file={path}"
        )
    # ★ 2026-12-05：这里**不能**加类型注解 —— ``capability`` 在本函数上方的
    #   契约 2 分支里已被推断成 ``NetworkCapability``，再注解一次会触发
    #   mypy ``no-redef``（实测）。也不改名：下方 ``PluginContext`` 与
    #   ``PluginNetworkClient`` 都读它，改名会牵动两处构造。
    #   统一类型靠下面两处赋值显式收窄到 ``Any``，让 ``None`` 与
    #   ``NetworkCapability`` 都可赋。
    network = None  # type: ignore[assignment]
    capability = None  # type: ignore[assignment]
    if "network" in {item.casefold() for item in metadata.permissions}:
        if config is None or egress is None:
            raise RuntimeError("网络插件只能由带Egress Broker的运行时加载")
        if not metadata.domains:
            raise ValueError("请求network权限的插件必须声明domains")
        # S52：域名与额度此前完全由插件自声明——"批准 network" 等于
        # "批准任意公网外传"。这里做两道机械收紧：
        # ① 域名必须是"可解析主机"形态：含至少一个点且非纯后缀（拒绝
        #    domains=["com"] 这类访问任意 *.com 的宽泛声明）；
        # ② maximum_requests 取「插件声明」与「配置 egress.maximum_requests
        #    上限」的较小值（配置 0 表示无上限，此时仍以插件声明为准）。
        _require_scoped_domains(metadata.domains)
        from .plugin_runtime import PluginNetworkClient

        declared = int(metadata.resource_limits.get("maximum_requests", 0))
        configured = 0
        if config is not None:
            egress_section = config.section("egress") or {}
            try:
                configured = int(egress_section.get("maximum_requests", 0) or 0)
            except (TypeError, ValueError):
                configured = 0
        if declared > 0 and configured > 0:
            maximum = min(declared, configured)
        else:
            maximum = declared or configured
        capability = egress.issue_capability(
            metadata.name,
            domains=tuple(metadata.domains),
            purposes=("plugin",),
            maximum_requests=maximum,
        )
        network = PluginNetworkClient(config, egress, capability)
    context = PluginContext(metadata, network)
    try:
        try:
            signature = inspect.signature(register)
        except (TypeError, ValueError):
            register(registry)
        else:
            if _signature_accepts(signature, registry, context):
                register(registry, context)
            elif _signature_accepts(signature, registry):
                register(registry)
            else:
                raise TypeError("插件register必须接受(registry)或(registry, context)")
    except Exception:
        # A failed registration must not leave a usable network capability
        # behind for an object captured during partial module setup.
        if capability is not None and egress is not None:
            egress.revoke_capability(capability)
        raise
    registry.plugins.append(metadata)

def _signature_accepts(signature: inspect.Signature, *arguments: Any) -> bool:
    try:
        signature.bind(*arguments)
    except TypeError:
        return False
    return True
