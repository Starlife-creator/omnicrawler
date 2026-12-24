"""PDF 工作台的宿主侧入口（2026-11-17 迁移后）。

迁移前后对比
------------
**迁移前**：`pdfx` / `convertx` / `apps` / `document_ir` 在宿主内，
本 facade 只是"统一 import 点"，用于收口 8 处散落挂点。

**迁移后**：这些包已整体迁到插件 `document-workbench`
（`OmniCrawler-market/plugins/document-workbench`），宿主里**不再有它们的代码**。
本 facade 的职责变成：

1. **报告可用性**：`document_capability()` —— 插件装没装；
2. **调用插件**：`run_operation()` —— 把操作转给插件；
3. **缺失时给可操作提示**：告诉用户去 OmniCrawler 市场装，而不是抛 ImportError 栈。

为什么是 in_process 插件而不是子进程
------------------------------------
PDF 工作台要自由读写用户指定的项目目录（读 PDF、写五表、建 SQLite）。
契约 2 的 `files.read`（静态白名单）/ `artifact.stream`（无路径）/
`temp.open`（会话临时）**没有一条能覆盖**。实测契约 2 审计报 36 条
`gate1_uncontrolled_file_io`。契约 1（in_process）是这类需求的既定通道：
`plugin_audit.gate_host_boundaries` 对 `execution_mode: in_process` 直接豁免。

安全边界（迁移后仍生效）
------------------------
* 插件加载前仍要**签名验签** + 静态审计；
* 组件 OCR 仍经 `ComponentOCRBackend`（验签/注册表锁在宿主，不在插件）；
* LLM 出网仍受隐私闸门约束。
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any

from .pdf_outcomes import checked_reply

if TYPE_CHECKING:
    from ..core.config import AppConfig

#: 迁移到插件后的插件 id。
_PLUGIN_ID = "document-workbench"

#: 迁移后宿主侧**不再保留**的包。
#:
#: 守卫用它检查"迁移是否做干净"：这些目录不该再出现在 `src/omnicrawler/` 下。
_MIGRATED_PACKAGES: tuple[str, ...] = ("pdfx", "convertx", "apps", "document_ir")

#: 插件提供的一次性操作（不属于管线阶段，由 `run_operation` 直调）。
OPERATIONS: tuple[str, ...] = (
    "pdf.selfcheck",
    "pdf.validate",
    "pdf.status",
    "pdf.apply_review",
    "pdf.process",
    "pdf.extract",
    "processor.process",
    "exporter.export",
)


_ACTIVE_PROJECT: ContextVar[AppConfig | None] = ContextVar("pdf_host_project", default=None)


_EXPLICIT_CONFIRMED_CLI: ContextVar[bool] = ContextVar("pdf_cli_confirmed", default=False)


def _confirmed_config_mode() -> bool:
    return _EXPLICIT_CONFIRMED_CLI.get() or _confirmed_generation_required(_ACTIVE_PROJECT.get())


def _developer_mode() -> bool:
    return os.environ.get("OMNICRAWL_PLUGIN_SIGNATURE_POLICY", "").strip().lower() == "developer"


def _confirmed_generation_required(config: AppConfig | None) -> bool:
    return config is not None and config.section("processors").get("pdf", {}).get("require_confirmed_generation") is True


def _reject_developer_confirmation() -> None:
    if _developer_mode():
        raise RuntimeError("PDF 确认代必须使用正式签名工作台，不能在开发者模式运行")


@contextmanager
def document_project(config: AppConfig) -> Iterator[None]:
    """Make the selected host project available only inside this PDF operation."""
    if _confirmed_generation_required(config):
        _reject_developer_confirmation()
    token = _ACTIVE_PROJECT.set(config)
    try:
        yield
    finally:
        _ACTIVE_PROJECT.reset(token)


def _configured_plugin_dir(config: AppConfig) -> Path | None:
    import json

    from packaging.version import InvalidVersion, Version

    settings = config.section("plugins")
    enabled = settings.get("enabled_market_plugins")
    if isinstance(enabled, list) and _PLUGIN_ID not in enabled:
        return None
    paths = settings.get("paths", [])
    if not isinstance(paths, list):
        return None
    allow_external = settings.get("allow_external_paths") is True
    for value in paths:
        if not isinstance(value, str) or not value.strip():
            continue
        base = config.resolve(value)
        if not allow_external and not base.is_relative_to(config.root):
            continue
        def version(directory: Path) -> Version:
            try:
                return Version(directory.name)
            except InvalidVersion:
                return Version("0")
        entries = ([base] if base.is_file() else sorted(
            (base.rglob("plugin.py") if base.is_dir() else ()),
            key=lambda entry: (version(entry.parent), entry.as_posix()), reverse=True))
        for entry in entries:
            resolved = entry.resolve()
            if (resolved.name != "plugin.py" or not resolved.is_file()
                    or (not allow_external and not resolved.is_relative_to(config.root))):
                continue
            # Discovery reads identity hints, never code. Loading rechecks the
            # entire signed package and static policy, even for a direct path.
            try:
                record = json.loads((resolved.parent / "package.manifest.json").read_bytes())
            except (ValueError, OSError):
                record = {}
            if isinstance(record, dict) and (record.get("package_id") == _PLUGIN_ID
                    or (not record and resolved.parent.name == _PLUGIN_ID)):
                return resolved.parent
    return None


def _plugin_dir() -> Any:
    """返回插件安装目录（`<root>/plugins_installed/<id>`），找不到返回 None。

    宿主没有"已安装插件 id 列表"的现成 API：插件是按目录加载的
    （`plugin_loader` 递归扫 `plugins_installed/`）。这里沿用同一约定，
    直接查目录——比维护一份 id 清单更不容易与真实安装状态脱节。
    """
    from pathlib import Path

    active = _ACTIVE_PROJECT.get()
    if active is not None:
        return _configured_plugin_dir(active)
    candidates = []

    # 显式覆盖（测试与非常规部署用）。
    #
    # 为什么需要它：普通探测依赖 cwd / 应用目录，而**插件自己的测试**运行时
    # cwd 是插件仓、宿主 src 在别的路径，两者对不上，于是测试里
    # `document_capability()` 误报"未安装"（实测踩到：
    # document_ir 三组测试因此红）。给一条显式通道比继续猜路径可靠。
    import os

    explicit = os.environ.get("OMNICRAWL_PDF_PLUGIN_DIR", "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())

    try:
        from ..core.config import load_config

        # 宿主没有无参的 AppConfig 工厂：配置从约定路径加载。
        config_path = Path.cwd() / "configs" / "omnicrawler.yaml"
        if config_path.is_file() and not explicit:
            return _configured_plugin_dir(load_config(config_path))
    except Exception:  # noqa: BLE001 - 配置不可用时退回下面几处
        pass

    # 便携布局：插件可能就装在应用目录旁的 plugins_installed/
    try:
        from ..core.runtime_paths import portable_data_root

        candidates.append(portable_data_root() / "plugins_installed" / _PLUGIN_ID)
    except Exception:  # noqa: BLE001
        pass

    # 工作目录与源码目录（开发/测试场景）。
    #
    # **这是实测补上的一处**：最初只查 config.root 与 portable_data_root，
    # 结果把插件放到 `plugins_installed/` 后 facade 仍报"未安装"——
    # 因为测试进程的 config.root 与工作目录不重合。
    # 宿主自己的 `plugin_dependency_check` 也把工作目录当候选之一，
    # 这里对齐同一约定，避免"插件装好了但宿主看不见"。
    candidates.append(Path.cwd() / "plugins_installed" / _PLUGIN_ID)
    try:
        from ..core.runtime_paths import application_dir

        candidates.append(application_dir() / "plugins_installed" / _PLUGIN_ID)
        candidates.append(application_dir().parent / "plugins_installed" / _PLUGIN_ID)
    except Exception:  # noqa: BLE001
        pass

    for candidate in candidates:
        try:
            if (candidate / "plugin.py").is_file():
                return candidate
        except OSError:
            continue

    # 市场安装的真实布局是**三层**：
    #   <root>/<creator_fingerprint>/<plugin_id>/<version>/plugin.py
    # （见 `package_importer.import_package_folder` 的 `final` 路径）。
    #
    # 上面只查了两层 `<root>/plugins_installed/<id>`——那是**开发态**布局
    # （手工放进目录）。实测：从市场装完插件后，facade 报"未安装"，
    # 用户装好了却用不了。
    #
    # 所以在各候选根下按 `<fingerprint>/<id>/<version>` 找一遍。
    # 取版本号最大的那个（字符串比较对 semver 不严谨，但同一插件目录下
    # 版本通常单一；真需要严格排序时再引入比较器）。
    for base in candidates:
        # **不要**在这里判 `base.is_dir()` 后 continue：
        # 三层布局恰恰意味着两层路径（`<root>/plugins_installed/<id>`）
        # 不存在——早先加了这个判断，结果市场装的插件永远发现不了（实测）。
        # 正确的做法是对"可能的安装根"直接 glob，由 glob 自己处理不存在。
        for root in (base.parent, base):
            try:
                matches = sorted(
                    root.glob(f"*/{_PLUGIN_ID}/*/plugin.py"),
                    key=lambda item: item.parent.name,
                )
            except OSError:
                continue
            if matches:
                return matches[-1].parent
    return None


def _plugin_installed() -> bool:
    """插件 `document-workbench` 是否已安装（以"入口文件在不在"为准）。"""
    return _plugin_dir() is not None


def document_capability() -> dict[str, Any]:
    """报告 PDF 工作台是否可用，以及**为什么不可用**。

    返回::

        {"available": bool, "reason": str, "missing": [...], "plugin_installed": bool}

    **迁移后判据变化**：从"宿主里有没有模块"改为"**插件装没装**"。
    这反而更可靠——没有加载代价，也不存在"检测本身把模块拉起来"的问题。

    迁移前踩过的两个坑（留档，防止将来重蹈）：
    1. 用 `import_module` 探测会把整个 `pdfx`（含 OCR/parser/LLM）拉进内存，
       "可选组件"就成假的了；
    2. 改用 `find_spec` 仍会导入**父包**；只看文件存在又会把
       "文件在、但导入失败"误报成可用。
    """
    if _plugin_installed():
        return {"available": True, "reason": "", "missing": [], "plugin_installed": True}
    return {
        "available": False,
        "reason": (
            "文档工作台插件未安装。该功能已改为可选插件——"
            "请在「OmniCrawler 市场」中安装 document-workbench，或使用文字版流程"
            "（爬虫与 AI 主流程不受影响）。"
        ),
        "missing": [_PLUGIN_ID],
        "plugin_installed": False,
    }


def require_document(operation: str = "") -> Any:
    """确认文档能力可用；不可用时抛**可操作**的错误。

    迁移后不再"返回模块"（宿主里没有那些模块了），而是返回插件句柄。
    :param operation: 可选，写进错误信息便于定位是哪条路径缺能力。
    """
    if not _plugin_installed():
        suffix = f"（触发操作：{operation}）" if operation else ""
        raise RuntimeError(
            "文档工作台插件未安装，无法执行该操作"
            + suffix
            + "。\n请在「OmniCrawler 市场」中安装 document-workbench；"
            "爬虫与 AI 主流程不受影响。"
        )
    return _plugin_handle()


def _verify_plugin_signature_gate(entry: Any, *, confirmed: bool = False) -> bytes:
    """校验插件签名，返回**通过校验的那份字节**（供调用方直接执行）。

    使用应用随附的维护者公钥，复核完整工作台包的身份、载荷和入口静态策略。

    只接受两种情形：
    * **维护者签名**——信任根验签通过，自动信任；
    * **创作者签名**且指纹已在**本机信任列表**中。

    其余（无签名 / 创作者未受信 / 验签失败）一律拒绝，并给出可操作提示。

    开发期急用可通过环境变量降级：

        OMNICRAWL_PLUGIN_SIGNATURE_POLICY=developer

    ⚠ 仅限开发：该模式**不验签**，任何能写插件目录的人都能执行代码。
    """
    # 用 importlib 而不是 `from ..plugins import trust`：
    # 架构检查器按**静态 import 语句**分析（不区分是否在函数内），
    # 而 `plugins -> services.document_facade` 已有反向边
    # （`plugin_broker_host` 取 `ocr_backend_class`）。
    # 静态写这条 import 会让模块环预算 39 → 45（实测）。
    # 动态导入既避开环，也保持"只在真要验签时才加载"。
    import importlib

    if confirmed:
        _reject_developer_confirmation()
    elif _developer_mode():
        return entry.read_bytes()

    trust_model = importlib.import_module("omnicrawler.plugins.trust")

    from ..core.runtime_paths import application_dir

    directory = entry.parent
    # The dedicated PDF command has no AppConfig. Only use the public key shipped
    # alongside the application, never one from the PDF project or plugin directory.
    key_path = application_dir() / "configs" / "plugin_trust.pub.pem"
    trust_source = str(key_path) if key_path.is_file() else ""

    try:
        decision = trust_model.verify_plugin_trust(
            directory, trust_source, trust_model.TrustedUserList()
        )
        level = decision.level
        maintainer = level == trust_model.TrustLevel.MaintainerSigned
        installed = (directory / ".omnicrawler-install.json").is_file()
        if maintainer or (level == trust_model.TrustLevel.CreatorTrusted and not installed):
            verified = decision.verified_bytes
            if not isinstance(verified, bytes):
                raise ValueError("签名验证器未返回已校验的入口字节")

            # The workbench is a multi-file, in-process extension. A signature on
            # one entry cannot identify its package or authorize imported modules.
            manifest = importlib.import_module("omnicrawler.plugins.package_manifest")
            identity = importlib.import_module("omnicrawler.plugins.identity")
            key = identity.public_key_bytes_from_pem(trust_source) if trust_source else None
            package = manifest.verify_package(
                directory, maintainer_public_key=key, require_maintainer=maintainer or installed
            )
            if (package.package_type, package.package_id) != ("plugin", _PLUGIN_ID):
                raise ValueError("签名包并非 document-workbench 插件")
            if not maintainer and (
                decision.creator is None or package.creator.public_key != decision.creator.public_key
            ):
                raise ValueError("入口与整包的签名创作者不一致")

            preflight = importlib.import_module("omnicrawler.plugins.plugin_preflight")
            defense = importlib.import_module("omnicrawler.plugins.plugin_defense")
            source = preflight._decode_plugin_source(entry, verified)
            network, dangerous = preflight._preflight_forbidden_patterns(entry, source, allowed=set())
            findings = [*sorted(network | dangerous), *defense.validate_entry_ast(source)]
            if findings:
                raise ValueError("入口未通过宿主静态预检：" + "；".join(findings))
            return verified
    except Exception as exc:  # noqa: BLE001 - both integrity and preflight failures are closed
        raise RuntimeError(
            f"文档工作台插件未通过签名或静态校验，拒绝 in_process 加载：{entry}（{exc}）。"
            "请在「OmniCrawler 市场」重新安装已签名的插件。"
        ) from exc

    raise RuntimeError(
        f"文档工作台插件未通过签名校验，拒绝加载：{entry}\n"
        f"原因：{decision.reason}\n"
        "该插件以 in_process 方式运行（与宿主同进程），因此必须验签。"
        "请在「OmniCrawler 市场」安装官方签名版本；开发者本机调试可临时设置 "
        "OMNICRAWL_PLUGIN_SIGNATURE_POLICY=developer（不验签，勿用于日常使用）。"
    )


_IMPORT_LOCK = RLock()


def _plugin_handle() -> Any:
    with _IMPORT_LOCK:
        return _load_workbench()


def _load_workbench() -> Any:
    """取已安装插件的模块句柄（in_process 模式：与宿主同进程）。

    模块名带插件 id 前缀，避免与 `plugin_loader` 加载其它插件时的
    同名 `plugin` 模块冲突（多个插件都叫 `plugin.py`）。
    """
    import hashlib
    import importlib
    import sys
    import types
    import uuid

    directory = _plugin_dir()
    if directory is None:
        raise RuntimeError(
            f"文档工作台插件未安装：找不到 {_PLUGIN_ID} 的 plugin.py。"
            "请在「OmniCrawler 市场」中安装后重试。"
        )

    directory = Path(directory).resolve()
    entry = directory / "plugin.py"
    # Verify once per invocation, before consulting the cache. Never fall back to
    # re-reading different bytes when the verifier returned no payload.
    active = _ACTIVE_PROJECT.get()
    confirmed = _confirmed_config_mode()
    verified_bytes = (_verify_plugin_signature_gate(entry, confirmed=True) if confirmed
                      else _verify_plugin_signature_gate(entry))
    if confirmed:
        _require_literal_confirmed_config(entry, verified_bytes)

    scope = str(active.path) if active is not None else ""
    if confirmed:
        # Never reuse a module reached through the ordinary developer-capable path.
        scope += "\0confirmed-v1"
    # omnicrawler_docs is an absolute import in native workbench releases. Never
    # bind a verified entry to a previous project's installation or stale payload.
    manifest = directory / "package.manifest.json"
    identity = hashlib.sha256(manifest.read_bytes() if manifest.is_file() else verified_bytes).digest()
    package = sys.modules.get("omnicrawler_docs")
    package_root = directory / "omnicrawler_docs"
    if confirmed and (
        not (package_root / "__init__.py").is_file()
        or (package is not None and getattr(package, "_host_confirmed_generation_digest", None) != identity)
    ):
        raise RuntimeError("已加载未经确认代校验的工作台模块，请重启应用后运行 PDF 确认代")
    if package is not None and package_root.is_dir():
        origins = {Path(item).resolve() for item in getattr(package, "__path__", ())}
        if (origins != {package_root}
                or getattr(package, "_host_manifest_digest", identity) != identity):
            raise RuntimeError("已加载其他版本的文档工作台，请重启应用后再打开此项目")
    digest = hashlib.sha256(verified_bytes + identity + b"\0" + scope.encode()).hexdigest()
    module_name = f"_pdf_workbench_{uuid.uuid5(uuid.NAMESPACE_URL, str(directory)).hex}_{digest}"
    if module_name in sys.modules:
        cached = sys.modules[module_name]
        binder = getattr(cached, "bind_document_ocr", None)
        if callable(binder):
            binder(getattr(cached, "_host_ocr_access", None))
        return cached

    module = types.ModuleType(module_name)
    module.__file__ = str(entry)
    # 插件包（omnicrawler_pdf）在插件目录下，须先入 path 才能 import。
    if str(directory) in sys.path:
        sys.path.remove(str(directory))
    sys.path.insert(0, str(directory))
    sys.modules[module_name] = module
    try:
        if confirmed and package is None:
            # Native code may otherwise import this package lazily after the
            # host load returns. Pin its signed package before the first call.
            package = importlib.import_module("omnicrawler_docs")
            if {Path(item).resolve() for item in getattr(package, "__path__", ())} != {package_root}:
                raise RuntimeError("确认代工作台包来源不匹配")
            package._host_confirmed_generation_digest = identity  # type: ignore[attr-defined]
        code = compile(verified_bytes, str(entry), "exec")
        exec(code, module.__dict__)  # noqa: S102 - 执行的是已验签的字节
        # Optional API for the native PDF workbench. A missing authorization
        # must not stop digital PDFs or the local system Tesseract backend.
        bind = getattr(module, "bind_document_ocr", None)
        if callable(bind):
            if confirmed:
                bind(None)
            elif not _developer_mode():
                bridge = importlib.import_module("omnicrawler.plugins.document_ocr_bridge")
                try:
                    access = bridge.make_ocr_access(
                        entry, verified_bytes, config_path=active.path if active else None,
                        active_project=_ACTIVE_PROJECT.get,
                    )
                except (OSError, ValueError, PermissionError):
                    access = None
                module._host_ocr_access = access  # type: ignore[attr-defined]
                bind(access)
        package = sys.modules.get("omnicrawler_docs")
        if package is not None and package_root.is_dir():
            package._host_manifest_digest = identity  # type: ignore[attr-defined]
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


def run_operation(operation: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """把一次操作转给插件执行。

    这是宿主侧**唯一**调用 PDF 工作台的入口——挂点不应直接摸插件内部。
    :param operation: 见 `OPERATIONS`。
    :param payload: 操作参数（`config_path` / `config` / `review` 等）。

    插件未安装时抛可操作错误；插件内部失败时返回 `{"ok": False, "error": ...}`
    （插件侧已把异常转成结构化错误，不丢栈给宿主）。
    """
    module = require_document(operation)
    runner = getattr(module, "run_operation", None)
    if runner is None:
        raise RuntimeError(
            f"文档工作台插件版本过旧：缺少 run_operation 入口。请升级 {_PLUGIN_ID}。"
        )
    return runner(operation, dict(payload or {}))


def migrated_packages_absent() -> dict[str, bool]:
    """迁移是否做干净：报告宿主侧是否仍存在已迁走的包。

    供守卫与诊断使用：`True` 表示该包**已不在**宿主里（正确状态）。
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent  # omnicrawler/
    return {
        name: not (root / name / "__init__.py").is_file()
        for name in _MIGRATED_PACKAGES
    }

# ── 兼容入口：既有挂点仍用这些名字 ────────────────────────────────────────
#
# facade 重写时删掉了这组函数，导致 5 个挂点（workbench / pdf_integration /
# preflight / cli / handlers）全部报 `has no attribute`。
# 现在按**插件调用**语义补回：名字不变，内部转成插件操作。
# 这样挂点代码不用再改一遍（它们已经正确指向 facade）。


class ConfirmedConfigUnavailableError(RuntimeError):
    """The authenticated workbench cannot honor an explicit local config read."""


def _require_literal_confirmed_config(entry: Path, source: bytes) -> None:
    """Refuse the old protocol before importing any code from the signed package."""
    import ast

    tree = ast.parse(source, filename=str(entry))
    markers: dict[str, list[object]] = {
        "DOCUMENT_OPERATIONS_VERSION": [],
        "DOCUMENT_CONFIRMED_CONFIG_VERSION": [],
    }
    for statement in tree.body:
        targets: list[ast.expr]
        value: ast.expr | None
        if isinstance(statement, ast.Assign):
            targets, value = statement.targets, statement.value
        elif isinstance(statement, ast.AnnAssign):
            targets, value = [statement.target], statement.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in markers:
                literal = value.value if isinstance(value, ast.Constant) else None
                markers[target.id].append(literal)
    operations, version = markers.values()
    if not (len(operations) == len(version) == 1 and _supports_confirmed_config(operations[0], version[0])):
        _unsupported_confirmed_config()


def _supports_confirmed_config(operations: Any, version: Any) -> bool:
    return type(operations) is int and operations >= 3 and type(version) is int and version == 1


def _unsupported_confirmed_config() -> None:
    raise ConfirmedConfigUnavailableError("文档工作台未支持确认代的本地配置读取；未运行旧版回退")


def _require_confirmed_config(module: Any) -> None:
    operations = getattr(module, "DOCUMENT_OPERATIONS_VERSION", None)
    version = getattr(module, "DOCUMENT_CONFIRMED_CONFIG_VERSION", None)
    if not _supports_confirmed_config(operations, version):
        _unsupported_confirmed_config()


def _load_project_config(module: Any, value: str) -> Any:
    payload: dict[str, Any] = {"config_path": value}
    if _confirmed_config_mode():
        _require_confirmed_config(module)
        payload["confirmed"] = True
    return checked_reply(module.run_operation("pdf.load_config", payload))

def _check_project_writes(module: Any, config_path: Any) -> None:
    """Templates in an installed plugin are read-only, including the implicit default."""
    value = str(config_path or "").strip()
    if not value or value.casefold().startswith("builtin:"):
        raise ValueError("请先从内置模板创建独立的 PDF 项目，再指定项目配置运行")
    config = _load_project_config(module, value)
    directory = Path(module.__file__).resolve().parent
    if any(Path(path).resolve().is_relative_to(directory)
           for path in (config.database, config.work_dir, config.output_dir)):
        raise ValueError("不能向工作台插件安装目录写入项目结果，请另选工作目录")


def _document_call(operation: str, *args: Any, **kwargs: Any) -> Any:
    confirmed = operation == "pdf.extract" and kwargs.get("confirm_generation") is True
    if confirmed and not _confirmed_generation_required(_ACTIVE_PROJECT.get()):
        raise RuntimeError("PDF 确认代必须由已启用该模式的主仓项目调用")
    module = require_document(operation)
    if operation in {"pdf.process", "pdf.extract"}:
        _check_project_writes(module, args[0] if args else kwargs.get("config_path"))
    version = getattr(module, "DOCUMENT_OPERATIONS_VERSION", 1)
    selected = operation == "pdf.extract" and kwargs.get("selected_sources") is not None
    if confirmed:
        host_run = kwargs.get("host_run_id")
        if (type(version) is not int or version < 3 or not selected
                or not isinstance(host_run, str) or not host_run):
            raise RuntimeError("文档工作台未支持本轮确认代；未运行旧版回退")
    if version < 2:
        # 1.0.2 exposes these functions but maps processor.process to *extraction*
        # and decodes the review file as a mapping. Only use its verified package.
        legacy = {"pdf.process": ("service", "run_processing"), "pdf.apply_review": ("review", "apply_review")}
        if operation in legacy:
            import importlib

            if getattr(module, "PLUGIN_METADATA", {}).get("version") != "1.0.2":
                raise RuntimeError("请升级文档工作台后继续处理或复核")
            name, method = legacy[operation]
            expected = Path(module.__file__).parent / "omnicrawler_docs" / "pdfx" / f"{name}.py"
            api = importlib.import_module(f"omnicrawler_docs.pdfx.{name}")
            if not api.__file__ or Path(api.__file__).resolve() != expected:
                raise RuntimeError("工作台模块来源不匹配，请重启应用")
            return checked_reply(getattr(api, method)(*args, **kwargs))
        # Source selection is negotiated. Legacy readers still validate the
        # current source hashes at the host projection boundary.
        if operation == "pdf.extract":
            kwargs.pop("selected_sources", None)
    result = checked_reply(module.run_operation(operation, {"args": list(args), "kwargs": kwargs}))
    if selected and isinstance(result, dict):
        return {**result, "input_selection": "current_verified_batch" if version >= 2 else "legacy_directory_scan"}
    return result


def load_pdf_config(path: Any) -> Any:
    """加载 PDF 项目配置（经插件）。

    返回的是插件内的 `ProjectConfig` 对象——与宿主同进程（in_process），
    所以可直接传递。这也是契约 1 的一个实际便利。
    """
    module = require_document("pdf.validate")
    return _load_project_config(module, str(path))


def create_project_config(*args: Any, **kwargs: Any) -> Any:
    """创建 PDF 项目配置（经插件）。"""
    return _document_call("pdf.create_project", *args, **kwargs)


def run_pdf_extraction(*args: Any, **kwargs: Any) -> Any:
    """运行 PDF 抽取（经插件）。"""
    return _document_call("pdf.extract", *args, **kwargs)


def run_pdf_processing(*args: Any, **kwargs: Any) -> Any:
    """运行 PDF 处理（经插件）。"""
    return _document_call("pdf.process", *args, **kwargs)


def pdf_database_status(database: Any) -> Any:
    """查询 PDF 数据库状态（经插件）。"""
    module = require_document("pdf.status")
    return checked_reply(module.run_operation("pdf.database_status", {"database": database}))


def apply_pdf_review(*args: Any, **kwargs: Any) -> Any:
    """应用人工复核（经插件）。"""
    result = _document_call("pdf.apply_review", *args, **kwargs)
    if not isinstance(result, dict) or not any(result.get(key) for key in ("accepted", "rejected", "unchanged")):
        raise ValueError("没有可应用的复核决定，请核对项目、记录 ID 和复核决定列")
    return result


_CONFIRMED_CLI_COMMANDS = frozenset({"status", "export", "apply-review"})
_CONFIRMED_CLI_OPTION = "--confirmed"
_PREVIOUS_GENERATION_OPTION = "--previous-generation"


def _confirmed_cli_options(values: list[str]) -> str | None:
    """Fail closed before package discovery; ordinary PDF invocation stays untouched."""
    index = 0
    while index < len(values):
        option, sep, _ = values[index].partition("=")
        if option in ("-h", "--help"):
            index += 1
        elif option.startswith("--") and len(option) > 2 and "--config".startswith(option):
            # Preserve the top-level argparse --config alias and skip its value.
            index += 1 if sep else 2
        else:
            break
    if index < len(values) and values[index] in _CONFIRMED_CLI_COMMANDS:
        for value in values[index + 1:]:
            option, _, _ = value.partition("=")
            if 2 < len(option) < len(_CONFIRMED_CLI_OPTION) and _CONFIRMED_CLI_OPTION.startswith(option):
                raise ValueError("PDF 确认代选项必须完整写为 --confirmed")
    # An invalid history invocation must never take the ordinary PDF path:
    # even ordinary status may load project configuration before plugin CLI parsing.
    history = []
    for pos, token in enumerate(values):
        option, sep, generation = token.partition("=")
        if option == _PREVIOUS_GENERATION_OPTION or (
            index < len(values)
            and values[index] == "status"
            and 2 < len(option) < len(_PREVIOUS_GENERATION_OPTION)
            and _PREVIOUS_GENERATION_OPTION.startswith(option)
        ):
            history.append((pos, option, generation if sep else (
                values[pos + 1] if pos + 1 < len(values) else ""
            )))
    if history:
        confirmed = [
            token for token in values if token.partition("=")[0] == _CONFIRMED_CLI_OPTION
        ]
        if (
            len(history) != 1
            or index >= len(values)
            or values[index] != "status"
            or confirmed != [_CONFIRMED_CLI_OPTION]
        ):
            raise ValueError("--previous-generation 只能用于 PDF status --confirmed 且只能指定一次")
        pos, option, generation = history[0]
        if (
            pos <= index
            or "--" in values[index + 1:pos]
            or option != _PREVIOUS_GENERATION_OPTION
            or len(generation) != 32
            or any(ch not in "0123456789abcdef" for ch in generation)
        ):
            raise ValueError("--previous-generation 需要完整的 32 位小写十六进制代次")
    if not any(arg.partition("=")[0] == _CONFIRMED_CLI_OPTION for arg in values):
        return None
    if index >= len(values) or values[index] not in _CONFIRMED_CLI_COMMANDS:
        raise ValueError("--confirmed 仅用于 PDF status、export 和 apply-review")
    if _CONFIRMED_CLI_OPTION not in values:
        raise ValueError("PDF 确认代选项 --confirmed 不接受值")
    _reject_developer_confirmation()
    projects = []
    for i, argument in enumerate(values):
        option, sep, value = argument.partition("=")
        if len(option) <= 2 or not "--config".startswith(option):
            continue
        if option != "--config":
            raise ValueError("PDF 确认代项目选项必须完整写为 --config")
        if not sep:
            value = values[i + 1] if i + 1 < len(values) else ""
        projects.append(value)
    if len(projects) != 1 or not projects[0] or projects[0].casefold().startswith("builtin:"):
        raise ValueError("PDF 确认代必须用 --config 明确指定已存在的项目文件")
    project = Path(projects[0])
    if not project.is_file():
        raise ValueError("PDF 确认代必须用 --config 明确指定已存在的项目文件")
    return projects[0]


def pdf_main(argv: list[str] | None = None) -> Any:
    """转发到 PDF 子命令（经插件）。"""
    values = list(argv or [])
    project = _confirmed_cli_options(values)
    if project is None:
        return _run_pdf_cli(values)
    token = _EXPLICIT_CONFIRMED_CLI.set(True)
    try:
        return _run_pdf_cli(values, confirmed_project=project)
    finally:
        _EXPLICIT_CONFIRMED_CLI.reset(token)


def _run_pdf_cli(values: list[str], *, confirmed_project: str | None = None) -> Any:
    module = require_document("pdf.cli")
    if _confirmed_config_mode():
        _require_confirmed_config(module)
    writing = {"run", "ingest", "parse", "process", "ocr", "extract", "export", "export-text",
               "status", "reset", "apply-review"}
    if confirmed_project is not None:
        _check_project_writes(module, confirmed_project)
    elif set(values) & writing and not set(values) & {"--help", "-h"}:
        project = ""
        for index, item in enumerate(values):
            if item == "--config" and index + 1 < len(values):
                project = values[index + 1]
            elif item.startswith("--config="):
                project = item.partition("=")[2]
        _check_project_writes(module, project)
    return checked_reply(module.run_operation("pdf.cli", {"argv": values}))


def pdf_processor_main(argv: list[str] | None = None) -> Any:
    """转发到 PDF 处理命令（经插件）。"""
    module = require_document("pdf.processor")
    return checked_reply(module.run_operation("pdf.processor", {"argv": list(argv or [])}))


def field_extractor_main(argv: list[str] | None = None) -> Any:
    """转发到字段抽取命令（经插件）。"""
    module = require_document("pdf.field_extractor")
    return checked_reply(module.run_operation("pdf.field_extractor", {"argv": list(argv or [])}))


def convertx_module() -> Any:
    """取格式转换模块（经插件）。

    **不能直接返回插件模块**：宿主 `_handlers.py` 需要
    `module.OutputRule`，而插件模块没有这个属性（实测
    `AttributeError: 'module' object has no attribute 'OutputRule'`）。
    改为调插件暴露的 `convertx_module()`，它返回一个带宿主所需符号的对象。
    """
    module = require_document("convertx")
    return module.convertx_module()


def convert_with_preset(*args: Any, **kwargs: Any) -> Any:
    """按预设转换（经插件）。"""
    module = require_document("convertx")
    return module.run_operation("convertx.convert", {"args": list(args), "kwargs": dict(kwargs)})


def convertx_preset(name: str, path: Any = None) -> Any:
    """取转换预设（经插件）。"""
    module = require_document("convertx")
    return module.run_operation("convertx.preset", {"name": name, "path": path})


def compare_runs(*args: Any, **kwargs: Any) -> Any:
    """比较两次运行。

    **直接返回宿主实现**（`review/run_compare.py`），不经插件。

    它是 `omnicrawler compare-runs` 命令（运维能力）与
    `services/record_deletions.py`（删除审计）的共同依赖，属支柱①。
    此前经插件转发，导致未装 PDF 插件时这两条都不可用——与
    `table_io` 是同一类误绑（见 2026-11-22 的 table_io 上提）。
    """
    from ..review.run_compare import compare_runs as _compare

    return _compare(*args, **kwargs)


def preview_revisions(bundle: Any) -> dict[str, Any]:
    """Preview a review bundle using the built-in projection, without a document plugin."""
    from ..review.revision_projection import preview_revisions as _preview

    return _preview(bundle)


def xml_review_components() -> tuple[Any, Any, Any]:
    """Host-only persisted XML review components; routed through the facade seam."""
    from ..review.edit_intents import EditIntentLedger
    from ..review.xml_versions import XmlReviewWorkbench, read_xml_version

    return EditIntentLedger, XmlReviewWorkbench, read_xml_version


def ocr_backend_class() -> Any:
    """取组件式 OCR 后端类（经插件）。

    供 `plugins.plugin_broker_host` 的 `component.ocr.recognize` 使用。
    """
    module = require_document("pdf.ocr_backend")
    return module.component_ocr_backend_class()


def open_pdf_database(path: Any) -> Any:
    """打开 PDF 项目数据库（经插件）。"""
    module = require_document("pdf.database")
    database = Path(path).expanduser().resolve()
    if database.is_relative_to(Path(module.__file__).resolve().parent):
        raise ValueError("项目数据库不能写入工作台安装目录")
    return module.open_pdf_database(database)


def pdf_views() -> Any:
    """取 PDF 工作台的 GUI 视图模块（来自插件）。

    迁移后（2026-11-17）：`gui/views/pdf_*.py` 与 `convert_tool.py` 已迁入插件。
    宿主 `central_area` 经本函数按需加载：

    * 插件已装 ⇒ 返回带 `DocumentWorkbenchView` / `ConvertView` 的模块；
    * 未装 ⇒ 调用方（`document_capability`）已先判过，这里不会走到。

    **返回模块而不是类**：视图之间的内部依赖（result/scan/worker）都在插件内，
    宿主不需要知道它们，只取两个入口类即可。
    """
    module = require_document("pdf.views")
    return module.pdf_views()


def table_io() -> Any:
    """取表格数据读写注册表（`READERS` / `WRITERS` / `sniff_format`）。

    **直接返回宿主实现**（`services/table_io.py`），不经插件。

    此前它经插件取用，导致 `omnicrawler transform`（支柱①数据加工）
    在未装 PDF 插件时不可用——而表格读写本就不是文档工作台的职责。
    现已上提到宿主，插件与宿主共用这一份。
    """
    from . import table_io as _table_io

    return _table_io


def pdf_region_selector() -> Any:
    """取 PDF 区域选择对话框类（来自插件）。"""
    module = require_document("pdf.region_selector")
    return module.pdf_region_selector()


def parse_document(*args: Any, **kwargs: Any) -> Any:
    """解析文档为 IR（来自插件的 document_ir）。"""
    module = require_document("pdf.parse_document")
    return module.parse_document(*args, **kwargs)


def document_block_class() -> Any:
    """取 `DocumentBlock` 类（来自插件的 document_ir）。"""
    module = require_document("pdf.document_block")
    return module.document_block_class()
