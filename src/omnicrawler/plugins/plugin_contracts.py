"""插件契约叶子模块：版本常量、来源目录、权限族、官方扩展点、元数据模型与注册类型。

本模块是 plugins 包内的**叶子**（不导入任何包内模块），供 plugins.py（注册表/加载器）
与 plugin_preflight.py（静态预检）共同依赖，避免循环导入。
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .._version import __version__

PLUGIN_API_VERSION = 1
CORE_VERSION = __version__

# 市场安装目录名：位于**项目根下该目录**的插件视为市场来源
# （维护者签名+信任根门禁）。市场来源判定必须是「规范的安装位置」，
# 而不是"路径里碰巧出现这个名字"——后者可被任意目录名伪造
# （审查报告 B10：把市场插件挪进 plugins/ 即逃脱维护者签名要求）。
MARKET_DIR_NAME = "plugins_installed"

# UI 权限族：本地来源插件自动放行（GUI 插件宿主按注册类型挂载）；
# 市场来源插件仍需 permission_grants 按插件和载荷显式批准。
UI_PERMISSIONS = frozenset(
    {"ui:theme", "ui:action", "ui:panel", "ui:status", "ui:background"}
)

# 运行扩展点由宿主定义，不能由插件任意发明。业务分类与检索标签分别使用
# PluginMetadata.category / tags；二者不参与运行路由。
OFFICIAL_PLUGIN_TYPES = frozenset(
    {
        "source",
        "fetcher",
        "processor",
        "exporter",
        "auth_provider",
        "parser",
        "extractor",
        "transformer",
        "hook",
        "ui",
        "resource_provider",
        "view",
    }
)

# 当前契约 2 已具备并接入 subprocess adapter 的扩展点。
SUBPROCESS_ADAPTER_PLUGIN_TYPES = frozenset(
    {
        "source",
        "fetcher",
        "processor",
        "exporter",
        "auth_provider",
        "parser",
        "extractor",
        "transformer",
        "hook",
        "resource_provider",
        "view",
    }
)

CONTRACT2_HOOK_EVENTS = (
    "before_run",
    "before_fetch",
    "after_fetch",
    "after_extract",
    "before_export",
    "after_export",
    "after_run",
    "on_error",
    "before_reprocess",
    "after_reprocess",
)

#: 组件能力名的形态：小写点分（`ocr.paddle` / `pdf.extract`）。
#: 与 `component_capability.COMPONENT_CAPABILITY_DOMAINS` 互补 ——
#: 那里列「哪些域算组件式」，这里只校验**名字形态**。
_COMPONENT_CAPABILITY_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z0-9][a-z0-9_.-]*$")

#: secrets 白名单项（manifest `secrets`）的合法引用名形态。
#:
#: ★ 必须与 `core.credentials._SECRET_REF` 的 `secret://<name>` 名字段同口径：
#:   只允许字母数字与 `_` / `.` / `-`，首字符必须是字母数字。
#:   于是 `/`、`\\`、`..`、控制字符**都不可能**通过 —— 白名单项一旦能写成路径，
#:   `secrets.get` 就成了「按路径读密钥库」的通道。
_SECRET_REF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


@dataclass(frozen=True, slots=True)
class PluginMetadata:
    name: str
    version: str = "0.0.0"
    api_version: int = PLUGIN_API_VERSION
    description: str = ""
    plugin_types: tuple[str, ...] = ()
    # 市场业务分类与标签只用于展示/检索，不决定加载到哪个 Registry 槽位。
    category: str = ""
    tags: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    # Contract 2 宿主能力协议的最低版本，例如 {"records.read": ">=1"}。
    # 它不同于 capabilities（展示用能力标签），会在启动子进程前 fail-closed。
    #
    # ★ 它**只能**写宿主协议名（受 `CAPABILITY_VERSIONS` 校验）：写 `{"ocr.paddle": ">=1"}`
    #   会当场 `ValueError: 宿主不支持插件要求的能力`。组件式能力请用
    #   `requires_components`（见下）。
    required_capabilities: dict[str, int | str] = field(default_factory=dict)
    # ★ 2026-11-27 新增：**组件能力**需求，例如 ("ocr.paddle",)。
    #
    #   为什么要单独一个字段：`required_capabilities` 的每个键必须先过
    #   `CAPABILITY_VERSIONS`（宿主协议版本表），而 `ocr.*` 永远不在那张表里。
    #   于是「插件的组件需求」此前**没有任何合法字段可以表达** ——
    #   `services/component_capability.py` 的 `resolve()` 拿一个不可能含
    #   `ocr.*` 的字段去匹配只认 `ocr.*` 的索引，**从诞生起恒为空**。
    #
    #   由 `component_capability.resolve()` 消费；缺失时给「装 X 组件」提示。
    requires_components: tuple[str, ...] = ()
    state_schema_version: int = 1
    domains: tuple[str, ...] = ()
    config_schema: dict[str, Any] = field(default_factory=dict)
    permissions: tuple[str, ...] = ()
    # ★ 2026-12-05 新增：manifest 声明的 secrets **白名单**（引用名，不含 `secret://` 前缀）。
    #
    #   此前 `PluginMetadata` 根本没有这个字段，而 `BrokerSecretsMixin` 与
    #   `resolve_auth_header` 都要求「ref 必须在 manifest 白名单内，否则 E_PERMISSION」
    #   —— 那个白名单在契约 2 路径上**恒为空**，等于 `secrets.get` 与 auth 注入
    #   永远不可用（E_INTERNAL：宿主未提供解析器）。现在由本字段如实声明。
    secrets: tuple[str, ...] = ()
    optional_dependencies: tuple[str, ...] = ()
    license: str = ""
    source_url: str = ""
    min_core_version: str = "0.0.1"
    max_core_version: str = ""
    fallback: str = "generic"
    resource_limits: dict[str, Any] = field(default_factory=dict)
    # Phase 1（B1 schema 扩展）：执行模式声明（in_process|subprocess，
    # 缺省 subprocess 无兼容语义）+ 第三方依赖声明（门 3 双向一致性）
    execution_mode: str = "subprocess"
    dependencies: tuple[dict[str, Any], ...] = ()
    # files:read 路径白名单（第 82 轮更名：原 files 与市场仓扫描允许列表冲突）
    input_files: tuple[str, ...] = ()
    # Phase 3（B2）：契约形态（2=handle 契约 2 / 1=register 契约 1 / 0=未知）
    contract_shape: int = 2
    # Absent means legacy broadcast. An explicit subscription must be nonempty.
    hook_events: tuple[str, ...] | None = None
    record_batch_v1: tuple[str, ...] = ()
    hook_scope: str = "project"

@dataclass(frozen=True, slots=True)
class PluginContext:
    metadata: PluginMetadata
    network: Any | None = None

@dataclass(frozen=True, slots=True)
class ThemeRegistration:
    """UI 主题注册：覆盖 VisualTokens 令牌的色值（#RRGGBB/#RRGGBBAA 或 rgba()）。"""

    theme_id: str
    label: str
    tokens: dict[str, str]

@dataclass(frozen=True, slots=True)
class UIActionRegistration:
    """菜单动作注册：点击回调（可接受 mw 参数或空参）。"""

    action_id: str
    label: str
    callback: Callable[..., Any]
    section: str = "plugins"

@dataclass(frozen=True, slots=True)
class UIPanelRegistration:
    """侧栏面板注册：widget_factory 返回 QWidget。"""

    panel_id: str
    title: str
    widget_factory: Callable[..., Any]

@dataclass(frozen=True, slots=True)
class StatusWidgetRegistration:
    """状态栏小部件注册：widget_factory 返回 QWidget。"""

    widget_factory: Callable[..., Any]

@dataclass(frozen=True, slots=True)
class BackgroundRegistration:
    """声明式本地媒体背景；绘制、文件选择和多媒体生命周期均由宿主管理。"""

    background_id: str
    label: str
    default_opacity: float = 0.24
    default_dim: float = 0.30

def _normalize_schema_fields(result: PluginMetadata, path: Path) -> PluginMetadata:
    """Phase 1（B1 schema 扩展）：execution_mode 枚举归一 + 新字段类型收敛。

    - execution_mode 非法枚举 → 拒绝（无兼容语义）；未声明 = subprocess；
    - plugin_types 归一为宿主受控的小写扩展点；未知类型拒绝；
    - tags / dependencies / input_files 收敛为 tuple（兼容插件以 list 声明）。
    """
    mode = str(result.execution_mode or "").strip()
    if mode == "":
        mode = "subprocess"
    if mode not in ("in_process", "subprocess"):
        raise ValueError(
            f"插件 {result.name} execution_mode 非法: {mode!r}（仅 in_process | subprocess）; file={path}"
        )
    if not isinstance(result.plugin_types, (list, tuple)):
        raise ValueError(f"插件 {result.name} plugin_types 必须是列表或元组; file={path}")
    plugin_types = tuple(
        dict.fromkeys(str(item).strip().casefold() for item in result.plugin_types if str(item).strip())
    )
    unknown_types = set(plugin_types) - OFFICIAL_PLUGIN_TYPES
    if unknown_types:
        raise ValueError(
            f"插件 {result.name} 声明未知运行扩展点: {sorted(unknown_types)}；"
            "自定义业务分类请使用 category/tags，能力名称请使用 capabilities; "
            f"file={path}"
        )
    hook_events = result.hook_events
    if hook_events is not None:
        if (mode != "subprocess" or "hook" not in plugin_types or not isinstance(hook_events, (list, tuple))
                or not hook_events or any(not isinstance(e, str) or e not in CONTRACT2_HOOK_EVENTS for e in hook_events)
                or len(set(hook_events)) != len(hook_events)):
            raise ValueError(f"插件 {result.name} hook_events 必须为 hook 的非空、不重复的正式生命周期事件列表")
        hook_events = tuple(hook_events)
    if result.hook_scope != "project" and (
        result.hook_scope != "selected" or not hook_events
        or not set(hook_events) <= {"before_run", "after_run"}
        or not set(plugin_types) - {"hook"}
    ):
        raise ValueError(f"插件 {result.name} hook_scope=selected 仅适用于自有操作的运行起止回调")
    from ..core.plugin_record_batch import valid_dataset

    batches = result.record_batch_v1
    # This is an XML-specific offer, not a general multi-role extension. The
    # parser remains registered but never receives a batch capability.
    xml_processor = (
        result.name == "xml-to-records" and set(plugin_types) == {"processor", "parser"}
        and not result.permissions and not result.secrets and batches in (["xml-rows"], ("xml-rows",))
        and isinstance(result.required_capabilities, dict)
        and {"processor.record_batch", "processor.record_batch.xml"} <= result.required_capabilities.keys()
    )
    if (not isinstance(batches, (list, tuple)) or len(batches) > 32
            or any(not valid_dataset(item) for item in batches) or len(set(batches)) != len(batches)
            or (batches and (mode != "subprocess" or (plugin_types != ("processor",) and not xml_processor)))):
        raise ValueError("record_batch_v1 仅允许子进程 processor 或显式受限的 XML processor/parser 声明有效数据集")
    batches = tuple(batches)
    tags = result.tags
    if isinstance(tags, str) or not isinstance(tags, (list, tuple)):
        raise ValueError(f"插件 {result.name} tags 必须是列表或元组; file={path}")
    if not isinstance(tags, tuple):
        tags = tuple(str(item) for item in tags)
    deps = result.dependencies
    if not isinstance(deps, tuple):
        deps = tuple(deps)
    input_files = result.input_files
    if not isinstance(input_files, tuple):
        input_files = tuple(str(item) for item in input_files)
    required_capabilities = result.required_capabilities
    if not isinstance(required_capabilities, dict):
        raise ValueError(f"插件 {result.name} required_capabilities 必须是映射; file={path}")
    required_capabilities = {
        str(name).strip(): requirement for name, requirement in required_capabilities.items()
    }
    from .plugin_broker import validate_required_capabilities

    validate_required_capabilities(required_capabilities)
    # ★ 2026-11-27：组件能力需求（`ocr.paddle` 这类）单独一个字段。
    #   它**不**过 `CAPABILITY_VERSIONS`（那张表只列宿主协议），
    #   但必须是不重复的非空字符串，且必须是组件式能力的形态（点分、小写）。
    raw_requires = result.requires_components
    if isinstance(raw_requires, str) or not isinstance(raw_requires, (list, tuple)):
        raise ValueError(
            f"插件 {result.name} requires_components 必须是列表或元组; file={path}"
        )
    requires_components: tuple[str, ...] = tuple(
        str(item).strip() for item in raw_requires if str(item).strip()
    )
    if len(set(requires_components)) != len(requires_components):
        raise ValueError(
            f"插件 {result.name} requires_components 含重复项; file={path}"
        )
    for capability in requires_components:
        if not _COMPONENT_CAPABILITY_RE.match(capability):
            raise ValueError(
                f"插件 {result.name} requires_components 项 {capability!r} 不是合法的点分能力名"
                f"（应形如 ocr.paddle）; file={path}"
            )
    # ★ 2026-12-05：secrets 白名单归一 + 形态校验（fail-closed）。
    raw_secrets = result.secrets
    if isinstance(raw_secrets, str) or not isinstance(raw_secrets, (list, tuple)):
        raise ValueError(f"插件 {result.name} secrets 必须是列表或元组; file={path}")
    secrets: tuple[str, ...] = tuple(
        str(item).strip() for item in raw_secrets if str(item).strip()
    )
    if len(set(secrets)) != len(secrets):
        raise ValueError(f"插件 {result.name} secrets 含重复项; file={path}")
    for ref in secrets:
        if ".." in ref or not _SECRET_REF_NAME_RE.fullmatch(ref):
            raise ValueError(
                f"插件 {result.name} secrets 项 {ref!r} 不是合法密钥引用名"
                "（只允许字母数字与 _ . -，禁止 / \\ .. 与控制字符）; "
                f"file={path}"
            )
    if not isinstance(result.state_schema_version, int) or result.state_schema_version < 1:
        raise ValueError(f"插件 {result.name} state_schema_version 必须是正整数; file={path}")
    if (
        mode == result.execution_mode
        and plugin_types == result.plugin_types
        and batches == result.record_batch_v1
        and hook_events == result.hook_events
        and str(result.category or "").strip() == result.category
        and tags is result.tags
        and deps is result.dependencies
        and input_files is result.input_files
        and required_capabilities == result.required_capabilities
        and requires_components == result.requires_components
        and secrets == result.secrets
    ):
        return result
    return PluginMetadata(
        name=result.name,
        version=result.version,
        api_version=result.api_version,
        description=result.description,
        plugin_types=plugin_types,
        category=str(result.category or "").strip(),
        tags=tags,
        capabilities=result.capabilities,
        required_capabilities=required_capabilities,
        requires_components=requires_components,
        state_schema_version=result.state_schema_version,
        domains=result.domains,
        config_schema=result.config_schema,
        permissions=result.permissions,
        secrets=secrets,
        optional_dependencies=result.optional_dependencies,
        license=result.license,
        source_url=result.source_url,
        min_core_version=result.min_core_version,
        max_core_version=result.max_core_version,
        fallback=result.fallback,
        resource_limits=result.resource_limits,
        execution_mode=mode,
        dependencies=deps,
        input_files=input_files,
        contract_shape=result.contract_shape,
        hook_events=hook_events,
        hook_scope=result.hook_scope,
        record_batch_v1=batches,
    )
