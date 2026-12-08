"""插件声明依赖的可用性预检（issue #75 §D）。

插件把第三方依赖声明在 ``PLUGIN_METADATA["dependencies"]``（``{name, version, license}``）。
缺依赖时插件往往在**运行到一半**才 ``ImportError``——更糟的是静默降级成"假成功"
（见 OmniCrawler-market#22 的 Cloudflare 页面被当成论文）。这里在运行前把声明依赖转成
预检检查项，给出可操作的提示。

**为什么本模块仍报 warning 而不是 error**：manifest 声明的是插件的**依赖全集**，不是
"本次配置一定用到"的子集——实测 `academic-paper-downloader` 声明 6 个依赖，其中
``playwright`` 只在 level 3（浏览器/校园 IP）才需要，``pypdf`` 只用于结果核验。
本模块管的是**预检展示**（run 之前给用户清单），因此仍是 warning。

★ **2026-12-05 更正（口径与实际一致）**：真正执行插件的加载路径是 **fail-closed** 的 ——
``plugin_loader`` 调 ``plugin_dep_roots.resolve_dependency_roots``，缺依赖/逃逸即**拒载**
（契约 2 子进程以 ``-I -S`` 启动、不含 site-packages，缺依赖必然半途 ``ImportError``）。
所以这里的 warning 不是「可以不装」，而是「装了才会被加载」。预检文案已同步该口径
（见 :func:`plugin_dependency_warnings`）。

只检查**会参与本次运行**的插件（``source.kind`` 提供者 + ``plugins.enabled_market_plugins``）：
把"装了但没启用"的插件的缺依赖也报出来是噪音。

## 第二条线：组件能力（2026-11-27）

与「第三方依赖」平行、但**不是同一件事**：

| | 依赖 | 组件能力 |
|---|---|---|
| 声明字段 | ``dependencies`` | ``requires_components`` |
| 缺失后果 | 运行到一半 ``ImportError`` | 运行到一半 ``ModuleNotFoundError`` / 组件调用失败 |
| 满足方式 | ``pip install X`` | 在市场里装一个组件 |

``plugin_component_requirements()`` 把「插件要 ``ocr.paddle``、但本机没装提供它的
组件」变成运行前的一条 warning + 「装哪个」的具体提示。

★ 为什么必须在预检里做，而不是只在市场侧：``component_capability.check_market()``
  管的是「**发布时**有没有组件兜底」，而「**用户机器上装没装**」只有预检知道。
  这条正是「函数写好了但零调用方」的那个洞 —— ``install_hint()`` 此前没有任何调用者。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from .plugin_dependency_versions import (
    PythonDependency,
    declared_dependencies,
    distribution_version_issue,
    import_root_of,
)
from .plugin_preflight import _decode_plugin_source, _static_plugin_metadata

__all__ = [
    "DependencyStatus",
    "import_name_candidates",
    "plugin_component_requirements",
    "plugin_dependency_requirements",
    "plugin_dependency_status",
    "plugin_dependency_warnings",
]

ENTRY_FILE = "plugin.py"
MANIFEST_FILE = "plugin.yaml"
_MAX_SCAN_DEPTH = 3


def import_name_candidates(name: str) -> tuple[str, ...]:
    """把声明的依赖名归一成**可探测的模块名候选**。

    生态约定写 import 名（``httpx``/``yaml``/``openpyxl``），但分发名（``PyYAML``、
    ``scikit-learn``）也时有出现 ⇒ 返回多个候选，**全部探测不到**才算缺失（避免误报）。
    """
    raw = name.strip()
    if not raw:
        return ()
    candidates = [raw, raw.replace("-", "_")]
    if raw.isupper() or any(char.isupper() for char in raw):
        candidates.append(raw.lower())
    return tuple(dict.fromkeys(item for item in candidates if item))


def _wanted_plugin_ids(config: Any) -> set[str]:
    """本次 run 会参与的插件 id：``source.kind``（若为插件）+ 已启用的市场插件。"""
    wanted: set[str] = set()
    source_kind = str(getattr(config, "source_kind", "") or "").strip()
    if source_kind:
        wanted.add(source_kind)
    plugins_cfg = config.section("plugins")
    enabled = plugins_cfg.get("enabled_market_plugins")
    if isinstance(enabled, (list, tuple)):
        wanted.update(str(item).strip() for item in enabled if str(item).strip())
    return wanted


def _plugin_roots(config: Any) -> list[Path]:
    """插件目录候选：配置声明的 ``plugins.paths`` + 市场安装目录 ``plugins_installed/``。"""
    roots: list[Path] = []
    plugins_cfg = config.section("plugins")
    for entry in plugins_cfg.get("paths", []) or []:
        text = str(entry).strip()
        if not text:
            continue
        try:
            roots.append(config.resolve(text))
        except (OSError, ValueError):  # 路径异常不阻断预检
            continue
    try:
        roots.append(Path(config.root) / "plugins_installed")
    except (AttributeError, TypeError):
        pass
    return roots


def _iter_plugin_dirs(root: Path, *, max_depth: int = _MAX_SCAN_DEPTH) -> Iterator[Path]:
    """广度受限地找出插件目录（含 ``plugin.py`` 或 ``plugin.yaml`` 的目录）。"""
    if not root.is_dir():
        return
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            has_entry = (current / ENTRY_FILE).is_file()
            has_manifest = (current / MANIFEST_FILE).is_file()
        except OSError:  # 不可读目录跳过，不阻断
            continue
        if has_entry or has_manifest:
            yield current
            continue
        if depth >= max_depth:
            continue
        try:
            children = sorted(entry for entry in current.iterdir() if entry.is_dir())
        except OSError:
            continue
        stack.extend((child, depth + 1) for child in children if not child.name.startswith("."))


def _declared_dependencies(plugin_dir: Path) -> tuple[str, list[PythonDependency]] | None:
    """读取插件声明：返回 ``(plugin_id, 依赖名列表)``；读不出则 ``None``。

    插件 id 取自 ``PLUGIN_METADATA["name"]``——与 ``plugin_loader`` 注册
    ``registry.sources[plugin_id]`` 时用的是同一个值，因此可与 ``source.kind`` 直接比对。
    """
    entry = plugin_dir / ENTRY_FILE
    if not entry.is_file():
        return None
    try:
        source = _decode_plugin_source(entry, entry.read_bytes())
        metadata = _static_plugin_metadata(entry, source)
    except (OSError, PermissionError, SyntaxError):
        # 插件自身的问题由加载路径报告；预检不越权判它，也不因此中断
        return None
    if metadata is None:
        return None
    return str(metadata.name), declared_dependencies(metadata.dependencies)


@dataclass(frozen=True, slots=True)
class DependencyIssue:
    plugin_id: str
    candidates: tuple[str, ...]
    reason: str
    requirement: str
    version_issue: bool
    bundled: bool = False

    @property
    def hint(self) -> str:
        if self.bundled:
            return self.reason
        suffix = f"；请为插件解释器提供相容的普通 Python 依赖（pip install '{self.requirement}'）" if self.requirement else ""
        return f"{self.reason}{suffix}。安装市场组件不替代该依赖"


def _bundled_module_evidence(
    plugin_dir: Path, plugin_id: str, dependencies: list[PythonDependency], config: Any,
) -> dict[str, bool]:
    """Only signed Python payloads are confirmed bundled. Neither state grants a worker root."""
    local = {
        dep.name for dep in dependencies if dep.name.isidentifier()
        and ((plugin_dir / f"{dep.name}.py").is_file() or (plugin_dir / dep.name).is_dir())
    }
    if not local:
        return {}
    from .package_manifest import MANIFEST_NAME, verify_package
    from .signing import load_public_key

    # A same-name local module with unverifiable provenance is still not a safe
    # reason to offer a PyPI installation. Keep it explicitly unresolved.
    findings = dict.fromkeys(local, False)
    if not (plugin_dir / MANIFEST_NAME).is_file():
        return findings
    try:
        # Display-only lookup. Verify the complete signed manifest, including
        # its hashes of plugin.py and bundled Python files. Do not read roots
        # from the package and never add the package directory to sys.path.
        sources = [getattr(config, "plugin_trust_public_key", "")]
        extra = config.section("plugins").get("trust_roots", []) if hasattr(config, "section") else []
        if isinstance(extra, list):
            sources.extend(extra)
        for source in sources:
            if not isinstance(source, str) or not source.strip():
                continue
            try:
                selected = source if "-----BEGIN" in source else str(config.resolve(source))
                key = load_public_key(selected).public_bytes_raw()
                verified = verify_package(plugin_dir, maintainer_public_key=key, require_maintainer=True)
            except (OSError, ValueError, TypeError):
                continue
            break
        else:
            return findings
        manifest_bytes = (plugin_dir / MANIFEST_NAME).read_bytes()
        if verified.package_type != "plugin" or verified.package_id != plugin_id or (
            hashlib.sha256(manifest_bytes).hexdigest() != verified.manifest_sha256
        ):
            return findings
        files = json.loads(manifest_bytes)["files"]
        for name in local:
            findings[name] = any(
                path == name + ".py" or path.startswith(name + "/") and path.endswith(".py") for path in files
            )
    except (OSError, ValueError, TypeError):
        pass
    return findings


def _dependency_issues(
    plugin_id: str, dependencies: list[PythonDependency], plugin_dir: Path, config: Any,
) -> Iterator[DependencyIssue]:
    bundled = _bundled_module_evidence(plugin_dir, plugin_id, dependencies, config)
    for dep in dependencies:
        candidates = import_name_candidates(dep.name)
        if dep.name in bundled:
            origin = "包内模块已按维护者签名清单验证" if bundled[dep.name] else "包内存在同名路径，未能按维护者签名确认"
            reason = f"{dep.name}：{origin}；不能据此确认独立发行版本或运行能力。请核对该插件的入口，不安装同名 PyPI 包"
            yield DependencyIssue(plugin_id, candidates, reason, "", False, bundled=True)
            continue
        selected = None
        for name in candidates:
            # Market dependency names identify top-level imports. Do not import
            # arbitrary parent packages by passing a dotted path to find_spec.
            if not name.isidentifier():
                continue
            try:
                selected = find_spec(name)
            except (ImportError, AttributeError, OSError, ValueError):
                continue
            if selected is not None:
                break
        reason = f"未安装 {dep.name}"
        if selected is not None:
            try:
                reason = distribution_version_issue(dep, import_root_of(selected))
            except OSError:
                reason = f"{dep.name}：无法确认实际导入根"
            if not reason:
                continue
        try:
            requirement = dep.requirement if all(c.isalnum() or c in "-._" for c in dep.name) and dep.name[0].isalnum() else ""
        except ValueError:
            requirement = ""
        yield DependencyIssue(plugin_id, candidates, reason, requirement, selected is not None)


def active_plugin_dependency_issues(config: Any) -> Iterator[DependencyIssue]:
    """Non-mutating check of dependencies in the host interpreter used to supply workers."""
    wanted = _wanted_plugin_ids(config)
    if not wanted:
        return
    seen: set[DependencyIssue] = set()
    for plugin_dir in _iter_plugin_paths(config):
        declared = _declared_dependencies(plugin_dir)
        if declared is None or declared[0] not in wanted:
            continue
        for issue in _dependency_issues(*declared, plugin_dir, config):
            if issue not in seen:
                seen.add(issue)
                yield issue


def plugin_dependency_requirements(config: Any) -> list[tuple[str, tuple[str, ...], str]]:
    """Backwards-compatible display view of the same version-aware preflight."""
    return [(issue.plugin_id, issue.candidates, issue.hint) for issue in active_plugin_dependency_issues(config)]


#: 已安装组件的清单（`installed.json`）相对工作区的路径。
#: 与 `services/workspace.py` 的 `component_manifest` 同源。
COMPONENT_MANIFEST_RELPATH = Path("components") / "installed.json"


def plugin_component_requirements(
    config: Any,
) -> list[tuple[str, tuple[str, ...], str]]:
    """本次 run 涉及插件中**缺失**的组件能力。

    与 `plugin_dependency_requirements` 是两条平行的线：

    | | 依赖（#75 §D）| 组件能力（本条）|
    |---|---|---|
    | 声明字段 | `dependencies` | `requires_components` |
    | 缺失后果 | 运行到一半 `ImportError` | 运行到一半 `ModuleNotFoundError` / 组件调用失败 |
    | 满足方式 | `pip install X` | 在市场里装一个组件 |

    ★ 为什么必须在这里而不是只在市场侧：`component_capability.check_market()`
      管的是「发布时有没有组件兜底」，而**用户机器上装没装**只有预检知道。
      两者缺一不可 —— 这条正是「写好了函数但零调用方」的那个洞。

    Returns:
        ``(插件 id, 缺失能力, 安装提示)`` 列表；无缺失时为空。
    """
    from ..core.runtime_paths import application_dir
    from ..services.component_capability import resolve
    from ..services.component_market_inventory import (
        language_data_configured,
        local_market_components,
        market_receipts,
        verified_language_data,
    )

    wanted = _wanted_plugin_ids(config)
    if not wanted:
        return []

    plugins: list[dict[str, Any]] = []
    for plugin_dir in _iter_plugin_paths(config):
        declared = _declared_component_needs(plugin_dir)
        if declared is None:
            continue
        plugin_id, capabilities = declared
        if plugin_id not in wanted or not capabilities:
            continue
        plugins.append({"id": plugin_id, "requires_components": list(capabilities)})
    if not plugins:
        return []

    components = _installed_components(config)
    # Legacy workspace inventory is declaration-based preflight only, never an
    # execution grant. The signed-snapshot checks below apply to market receipts.
    if resolve(plugins, components).ok:
        return []
    catalog = local_market_components()
    roots = (Path(config.root) / "components", application_dir() / "components")
    receipts = market_receipts(roots)
    verified_language = False
    for entry in catalog:
        if entry.get("id") != "tesseract-chi-sim":
            continue
        for receipt in receipts:
            if not verified_language_data(receipt, entry):
                continue
            verified_language = True
            if language_data_configured(receipt):
                # Only this exact, visible language is provided; never the engine.
                components.append({"id": entry["id"], "kind": "data",
                                   "provides": ["text.ocr-language-chi-sim"]})
                break
    findings: list[tuple[str, tuple[str, ...], str]] = []
    for check in resolve(plugins, components).checks:
        if not check.ok:
            findings.append((check.plugin_id, tuple(check.missing), _market_missing_hint(check, catalog, receipts, verified_language)))
    return findings


def _market_missing_hint(check: Any, catalog: list[dict[str, Any]], receipts: list[dict[str, Any]],
                         verified_language: bool) -> str:
    from ..services.component_capability import component_provisions
    from ..services.component_market_inventory import matches_catalog

    providers = component_provisions(catalog)
    hints = []
    for capability in check.missing:
        owners = providers.get(capability, [])
        installed = [entry for entry in catalog if entry.get("id") in owners
                     and any(matches_catalog(receipt, entry) for receipt in receipts)]
        if capability == "text.ocr-language-chi-sim" and verified_language:
            hints.append(f"{capability}：中文语言文件已按签名快照校验，但 TESSDATA_PREFIX 未指向该数据目录；"
                         "请为本次 Tesseract 进程配置相应 tessdata（多语言需同时备齐），无需重装或改变全局环境。")
        elif installed:
            ids = ", ".join(str(entry["id"]) for entry in installed)
            hints.append(f"{capability}：已有匹配市场配方的安装凭据（{ids}），"
                         "但当前插件入口未验证可用；安装不等于模型或运行协议已就绪，请勿重复安装。")
        elif owners:
            hints.append(f"{capability}：本地已验签目录列出 {', '.join(owners)}，请在组件市场核对版本与运行条件。")
        else:
            hints.append(f"{capability}：未在本地已验签的目录快照找到；请刷新组件市场再核对。")
    return "\n".join(hints)


def _installed_components(config: Any) -> list[dict[str, Any]]:
    """读工作区的 `components/installed.json`，折成 capability 模块要的形状。

    **读不到就返回空列表**（不是抛异常）：预检不该因为清单缺失而失败 ——
    清单不存在等价于「一个组件都没装」，那正好是要报的那个 warning。
    """
    import json

    try:
        workspace = Path(config.workspace)
    except (AttributeError, TypeError):
        return []
    manifest = workspace / COMPONENT_MANIFEST_RELPATH
    if not manifest.is_file():
        return []
    try:
        document = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(document, dict):
        return []
    entries: list[dict[str, Any]] = []
    for name, entry in document.items():
        if not isinstance(entry, dict):
            continue
        provides = entry.get("provides")
        entries.append(
            {"id": str(entry.get("name") or name), "kind": entry.get("kind"),
             "provides": list(provides) if isinstance(provides, (list, tuple)) else []}
        )
    return entries


def _declared_component_needs(plugin_dir: Path) -> tuple[str, tuple[str, ...]] | None:
    """从插件目录读出 `(plugin_id, requires_components)`；读不到返回 None。

    与 `_declared_dependencies` 同套路：`plugin.py` 的 `PLUGIN_METADATA` 优先，
    其次 `plugin.yaml`。**只在两处都没有时返回 None** —— 那是「这个插件没有组件需求」
    的正常形态，不是错误。
    """
    metadata = _plugin_metadata(plugin_dir)
    if not isinstance(metadata, dict):
        return None
    plugin_id = str(metadata.get("name") or plugin_dir.name).strip()
    if not plugin_id:
        return None
    raw = metadata.get("requires_components")
    if isinstance(raw, str) or not isinstance(raw, (list, tuple)):
        return (plugin_id, ())
    capabilities = tuple(
        str(item).strip().lower() for item in raw if str(item).strip()
    )
    return (plugin_id, capabilities)


def _plugin_metadata(plugin_dir: Path) -> dict[str, Any] | None:
    """读插件元数据：`plugin.py` 的 `PLUGIN_METADATA` 优先，其次 `plugin.yaml`。"""
    entry = plugin_dir / ENTRY_FILE
    if entry.is_file():
        try:
            source = _decode_plugin_source(entry, entry.read_bytes())
            static = _static_plugin_metadata(entry, source)
        except (OSError, ValueError, SyntaxError):
            static = None
        if static is not None:
            return {
                "name": static.name,
                "requires_components": list(static.requires_components),
            }
    manifest = plugin_dir / MANIFEST_FILE
    if manifest.is_file():
        try:
            import yaml

            loaded = yaml.safe_load(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(loaded, dict):
            return loaded
    return None


def _iter_plugin_paths(config: Any) -> Iterable[Path]:
    for root in _plugin_roots(config):
        yield from _iter_plugin_dirs(root)


def plugin_dependency_warnings(config: Any) -> list[str]:
    """把缺失依赖渲染成可直接展示的一句话（GUI/CLI 共用同一措辞）。"""
    return [
        f"插件 {plugin_id} 声明的依赖不满足：{candidates[0]}（{hint}）；"
        "契约 2 插件在加载期会被拒绝运行"
        for plugin_id, candidates, hint in plugin_dependency_requirements(config)
    ]


@dataclass(frozen=True, slots=True)
class DependencyStatus:
    """单个插件的**只读**依赖状态（决策四：打开即检测，不冻结 UI、不弹框）。

    ``missing`` 为空即"依赖齐全"（§R2 ⇒ GUI 静默，不打扰用户）；非空时 GUI 只画
    徽标，把"是否安装"留给用户主动点击（决策四 A：只读）。
    """

    plugin_id: str
    declared: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    requirements: tuple[str, ...] = field(default=())
    details: tuple[str, ...] = ()
    version_issues: tuple[str, ...] = ()
    bundled_issues: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        """依赖齐全（含"未声明依赖"这一平凡情形）。"""
        return not self.missing


def plugin_dependency_status_from_dir(plugin_dir: Path, *, config: Any = None) -> DependencyStatus | None:
    """对**单个**插件目录做只读依赖探测；读不出声明时返回 ``None``。

    与 ``plugin_dependency_requirements`` 共用同一套探测口径（``import_name_candidates``
    + ``find_spec``），保证"运行前预检"与"打开即检测"给出**一致**的结论——
    两处判据不重复定义（判据只留一处）。
    """
    declared = _declared_dependencies(plugin_dir)
    if declared is None:
        return None
    plugin_id, dependencies = declared
    issues = list(_dependency_issues(plugin_id, dependencies, plugin_dir, config))
    return DependencyStatus(
        plugin_id=plugin_id,
        declared=tuple(dep.name for dep in dependencies),
        missing=tuple(issue.candidates[0] for issue in issues),
        requirements=tuple(issue.requirement for issue in issues if issue.requirement),
        details=tuple(issue.reason for issue in issues),
        version_issues=tuple(issue.candidates[0] for issue in issues if issue.version_issue),
        bundled_issues=tuple(issue.candidates[0] for issue in issues if issue.bundled),
    )


def plugin_dependency_status(config: Any) -> dict[str, DependencyStatus]:
    """扫描**全部**已装插件（不限于本次 run 参与者）的依赖状态。

    决策四「打开即检测」的数据源：市场页只需展示**已安装**插件的依赖徽标，
    与"本次 run 是否启用"无关，因此这里不沿用 ``_wanted_plugin_ids`` 过滤。
    """
    result: dict[str, DependencyStatus] = {}
    for plugin_dir in _iter_plugin_paths(config):
        status = plugin_dependency_status_from_dir(plugin_dir, config=config)
        if status is None:
            continue
        # 同一 id 多次出现（多路径）时保留信息更全的一条（missing 更多者优先）
        existing = result.get(status.plugin_id)
        if existing is None or len(status.missing) > len(existing.missing):
            result[status.plugin_id] = status
    return result


def plugin_dependency_status_for_root(plugins_root: Path, *, config: Any = None) -> dict[str, DependencyStatus]:
    """按**目录**（而非 AppConfig）扫描依赖状态——GUI 市场页只有安装根目录。

    与 ``plugin_dependency_status`` 同口径，只是把"路径枚举"换成显式根目录，
    供 plugin_market / dependency badge 在无 config 对象的场景复用。
    """
    result: dict[str, DependencyStatus] = {}
    if not plugins_root.is_dir():
        return result
    for plugin_dir in _iter_plugin_dirs(plugins_root):
        status = plugin_dependency_status_from_dir(plugin_dir, config=config)
        if status is None:
            continue
        existing = result.get(status.plugin_id)
        if existing is None or len(status.missing) > len(existing.missing):
            result[status.plugin_id] = status
    return result
