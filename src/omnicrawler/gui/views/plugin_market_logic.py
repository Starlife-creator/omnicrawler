"""OmniCrawler 市场面板的纯逻辑：目录条目解析、权限风险分级、版本兼容性裁决与安装审查文案。

从 plugin_market.py 迁出（P1-3 第一批）。无 Qt 依赖，可独立单测；
 heavyweight 依赖（plugin_broker / egress / AppConfig）保持函数内懒加载。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..._version import __version__
from ...core.versions import version_key
from ...plugins.plugins import OFFICIAL_PLUGIN_TYPES
from ..i18n import _


def _project_root_of(base: str | Path | None) -> Path:
    if base:
        return Path(base)
    # src/omnicrawler/gui/views/plugin_market_logic.py -> 上溯 4 级到项目根（与原模块同目录）
    return Path(__file__).resolve().parents[4]


_CATALOG_PURPOSE = "plugin"

_TYPE_LABELS = {
    "source": _("数据源"),
    "fetcher": _("抓取器"),
    "processor": _("处理器"),
    "parser": _("解析器"),
    "extractor": _("提取器"),
    "auth_provider": _("认证"),
    "transformer": _("转换器"),
    "exporter": _("导出器"),
    "hook": _("生命周期"),
    "ui": _("原生界面"),
    "resource_provider": _("本地资源"),
    "view": _("声明式界面"),
}


def _entry_strings(entry: dict[str, Any], key: str) -> tuple[str, ...]:
    raw = entry.get(key, [])
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _entry_plugin_types(entry: dict[str, Any]) -> tuple[str, ...]:
    """读取运行扩展点；旧 catalog 从 category/tags 做保守兼容推断。"""
    raw = entry.get("plugin_types")
    if isinstance(raw, (list, tuple)):
        values = [str(item).strip().casefold() for item in raw]
        return tuple(dict.fromkeys(item for item in values if item in OFFICIAL_PLUGIN_TYPES))
    candidates = [entry.get("category"), *_entry_strings(entry, "tags")]
    inferred = [str(item).strip().casefold() for item in candidates]
    return tuple(dict.fromkeys(item for item in inferred if item in OFFICIAL_PLUGIN_TYPES))


def _permission_risk(entry: dict[str, Any]) -> tuple[str, str]:
    permissions = {
        str(item).strip().casefold()
        for item in _entry_strings(entry, "permissions")
        if str(item).strip()
    }
    if (
        str(entry.get("execution_mode") or "subprocess") == "in_process"
        # component:ocr 会让宿主代为启动**已验签的外部可执行文件**并读回其输出。
        # 这比纯数据权限重（跨进程执行 + 读外部产物），按高风险呈现。
        or permissions & {"secrets:read", "responses:payload", "render:scripted", "component:ocr"}
    ):
        return "high", _("高风险")
    if permissions & {
        "network:scoped",
        "records:write",
        "responses:read",
        "artifacts:write",
        "files:read",
        "temp:write",
        "resources:read",
        "surfaces:background",
        "surfaces:foreground",
        "render:local",
    }:
        return "medium", _("需授权")
    return "low", _("低风险")


def _version_tuple(value: str) -> tuple[int, ...]:
    """转出 `core.versions.version_key`（判据只有一份，见该模块 docstring）。

    保留本名与签名是为了不动既有调用点与测试；**不要在这里重新实现比较**。
    """
    return version_key(value)


def _compatibility(entry: dict[str, Any], current: str = __version__) -> tuple[str, str]:
    """覆盖市场现用的简单版本约束；无法判断时明确显示未知而不误拦截。"""
    from ...plugins.plugin_broker import validate_required_capabilities

    required_capabilities = entry.get("required_capabilities", {})
    if not isinstance(required_capabilities, dict):
        return "blocked", _("能力版本声明无效")
    try:
        validate_required_capabilities(required_capabilities)
    except ValueError as exc:
        return "blocked", _("宿主能力不兼容：") + str(exc)
    constraint = str(entry.get("compatible_core") or "").strip()
    if not constraint:
        return "unknown", _("兼容性未知")
    current_version = _version_tuple(current)
    if not current_version:
        return "unknown", _("兼容性未知")
    for clause in (item.strip() for item in constraint.split(",")):
        matched = False
        for operator in (">=", "<=", "==", ">", "<"):
            if not clause.startswith(operator):
                continue
            target = _version_tuple(clause[len(operator):].strip())
            if not target:
                return "unknown", _("兼容性未知")
            comparisons = {
                ">=": current_version >= target,
                "<=": current_version <= target,
                "==": current_version == target,
                ">": current_version > target,
                "<": current_version < target,
            }
            if not comparisons[operator]:
                return "incompatible", _("不兼容当前版本")
            matched = True
            break
        if not matched:
            return "unknown", _("兼容性未知")
    return "compatible", _("兼容")


def _reviewed(entry: dict[str, Any]) -> bool:
    """「已审核」＝维护者复签通过（M5 裁定：已审核＝流程状态，作者可以是任何人）。

    数据源：catalog 条目声明的维护者包签名文件（市场 CI 会校验其存在与有效）。
    ★ 「官方」徽章（作者身份维度）**暂缺**：需要市场侧发布「官方认证作者」数据源
      才能落地，客户端不能自己发明 —— 已登记《审查记录》§10.4。
    """
    return bool(str(entry.get("maintainer_package_signature_file") or "").strip())


def _append_market_event(dest_root: Path, action: str, plugin_id: str, *, version: str = "") -> bool:
    """本地审计日志（§十 P1）：安装/卸载事件追加进 `.market-events.jsonl`。

    best-effort：写失败返回 False（磁盘满/只读），**不阻断主流程**但调用方可感知。
    """
    import json as _json
    from datetime import UTC, datetime

    entry = {
        "ts": datetime.now(UTC).isoformat(timespec="seconds"),
        "action": action,
        "plugin_id": plugin_id,
        "version": version,
    }
    log_path = Path(dest_root) / ".market-events.jsonl"
    try:
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(_json.dumps(entry, ensure_ascii=False) + chr(10))
        return True
    except OSError:
        return False


def _read_market_events(dest_root: Path) -> list[dict[str, Any]]:
    """读取本地审计日志（损坏行跳过，不中断）。"""
    import json as _json

    log_path = Path(dest_root) / ".market-events.jsonl"
    if not log_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = _json.loads(line)
        except _json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def _installed_version(plugin_dir: Path) -> str:
    """读取已安装插件声明的版本（AST 静态读，不执行代码）。"""
    from ...plugins.plugin_audit import _extract_static_metadata

    meta = _extract_static_metadata(plugin_dir)
    if not meta:
        return ""
    return str(meta.get("version") or "").strip()


def _update_available(entry: dict[str, Any], installed_version: str) -> str | None:
    """更新检查：catalog 的 versions 里有比已装版本更新的 ⇒ 返回最新版本号，否则 None。

    版本目录（entry["versions"]）是市场发布流程写死的真源；比较用与 _compatibility 相同的 _version_tuple（非数字段忽略）。
    """
    available = [v for v in (entry.get("versions") or {}) if isinstance(v, str)]
    current = _version_tuple(installed_version or "")
    if not available or not current:
        return None
    newer = [v for v in available if _version_tuple(v) > current]
    return max(newer, key=_version_tuple) if newer else None


def _validate_market_source(url: str) -> str | None:
    """校验用户输入的市场源；返回错误消息，合法返回 None（§10.2 #4 多市场源）。

    确定性规则：https 远程源与含 catalog.json 的本地目录合法；其余拒绝——
    市场源承载签名信任，明文 http 不作为默认选项（私网防线在 egress 层，
    这是入口侧的第一道确认）。
    """
    text = (url or "").strip()
    if not text:
        return _("市场源不能为空")
    if text.startswith("https://"):
        return None
    candidate = Path(text)
    if (candidate / "catalog.json").is_file():
        return None
    if text.startswith("http://"):
        return _("明文 http 不作为市场源：请使用 https 或本地目录")
    return _("市场源必须是 https:// URL 或含 catalog.json 的本地目录")


def _tombstone_reason(catalog: dict[str, Any], plugin_id: str) -> str | None:
    """查目录的 tombstones（§4.6 / CATALOG_SCHEMA）：已下架的插件**不得静默消失**。

    数据契约（市场仓 CATALOG_SCHEMA.md 已定义）：
      tombstones: [{id, removed_at, reason}]，与现存目录互斥（生成器拒绝冲突）。
    返回人话提示；不在 tombstones 里则返回 None。
    """
    raw = catalog.get("tombstones")
    if not isinstance(raw, list):
        return None
    for item in raw:
        if not isinstance(item, dict) or str(item.get("id") or "") != plugin_id:
            continue
        reason = str(item.get("reason") or "").strip()
        removed_at = str(item.get("removed_at") or "").strip()
        parts = [part for part in (_("已下架"), removed_at, reason) if part]
        return "：".join(parts[:1]) + (f"（{removed_at}）" if removed_at else "") + (f"：{reason}" if reason else "")
    return None


def _installed_scope(plugin_dir: Path) -> dict[str, Any] | None:
    """读取已安装插件声明的权限（AST 静态读，**不执行代码**）。

    ★ 安装元数据（install meta）只有哈希不含权限 ⇒ 只能从插件本体的
      PLUGIN_METADATA 取（复用 plugin_audit 的静态提取器）。
    """
    from ...plugins.plugin_audit import _extract_static_metadata

    try:
        return _extract_static_metadata(plugin_dir)
    except (UnicodeError, RecursionError):
        return None


def _installed_permissions(plugin_dir: Path) -> list[str]:
    return list(_entry_strings(_installed_scope(plugin_dir) or {}, "permissions"))


def _scope_diff(previous: dict[str, Any] | None, entry: dict[str, Any]) -> dict[str, list[str]]:
    old = previous or {}
    diff = _permission_diff(list(_entry_strings(old, "permissions")), entry)
    old_domains = {value.casefold().rstrip(".") for value in _entry_strings(old, "domains")}
    new_domains = _entry_strings(entry, "domains")
    added = list(dict.fromkeys(value for value in new_domains if value.casefold().rstrip(".") not in old_domains))
    if added:
        diff["added_domains"] = added
    if previous is None:
        diff["unknown"] = [_("无法读取已安装版本的权限声明，请重新确认完整权限。")]
    new_mode = str(entry.get("execution_mode") or "subprocess")
    old_mode = str(old.get("execution_mode") or "subprocess")
    if new_mode != old_mode:
        diff["mode"] = [old_mode, new_mode]
    return diff


def _permission_diff(previous: list[str], entry: dict[str, Any]) -> dict[str, list[str]]:
    """更新前后的权限差异（§4.6：更新扩大权限必须重新呈现并处理授权）。

    「扩权」判据＝**新增**权限（删除不算扩权——收窄权限不需要用户重新授权）。
    比较大小写不敏感（权限名按 casefold 归一），展示保留原写法。
    """
    old = {item.casefold() for item in previous}
    new_items = [item for item in _entry_strings(entry, "permissions")]
    new_folded = {item.casefold() for item in new_items}
    return {
        "added": [item for item in new_items if item.casefold() not in old],
        "removed": [item for item in previous if item.casefold() not in new_folded],
    }


def _permission_diff_text(diff: dict[str, list[str]]) -> str:
    lines: list[str] = []
    if diff.get("added"):
        lines.append(_("新增权限：") + ", ".join(diff["added"]))
    if diff.get("removed"):
        lines.append(_("移除权限：") + ", ".join(diff["removed"]))
    if diff.get("added_domains"):
        lines.append(_("新访问域名：") + ", ".join(diff["added_domains"]))
    if diff.get("mode"):
        lines.append(_("执行模式变化：") + " → ".join(diff["mode"]))
    lines.extend(diff.get("unknown", []))
    return "\n".join(lines)


def _official(entry: dict[str, Any], catalog: dict[str, Any] | None = None) -> bool:
    """「官方」＝条目 publisher 命中 catalog 顶层的官方认证作者名单。

    数据源（2026-09-22 维护者拍板）：market catalog 顶层 official_publishers，
    名单随 catalog 签名发布、不可篡改。旧版 catalog 无此字段 ⇒ 一律非官方（向后兼容，
    不得由客户端从 publisher 写死推斷——那是在发明对外信任语义）。
    """
    if not catalog:
        return False
    raw = catalog.get("official_publishers")
    if not isinstance(raw, list):
        return False
    officials = {str(item).strip().casefold() for item in raw if str(item).strip()}
    publisher = str(entry.get("publisher") or "").strip().casefold()
    return bool(publisher) and publisher in officials


def _badges(entry: dict[str, Any], catalog: dict[str, Any] | None = None) -> tuple[str, ...]:
    """卡片与详情的徽章（M5：官方＝作者身份、已审核＝流程状态，两个维度**非互斥**）。"""
    badges: list[str] = []
    if _official(entry, catalog):
        badges.append(_("官方"))
    if _reviewed(entry):
        badges.append(_("已审核"))
    if _permission_risk(entry)[0] == "high":
        badges.append(_("高权限"))
    return tuple(badges)


def dependency_badge(status: Any) -> str:
    """把一个插件依赖状态渲染成**只读徽标文本**（决策四 A：打开即检测，不弹框）。

    只读的边界：本函数**只**返回展示文本，不触发任何安装/网络动作。
    ``missing`` 为空（含"未声明依赖"）⇒ 返回空串，由调用方静默处理（§R2）；
    有缺失 ⇒ 返回``[缺依赖 N]``，具体名字放进 tooltip/详情，不在列表行里堆长文。
    """
    if status is None:
        return ""
    missing = tuple(getattr(status, "missing", ()) or ())
    if not missing:
        return ""
    return _("[缺依赖 {0}]").format(len(missing))


def dependency_badge_tooltip(status: Any) -> str:
    """缺依赖徽标的悬浮说明（只读，列全部缺失项；齐全时为空）。"""
    if status is None:
        return ""
    missing = tuple(getattr(status, "missing", ()) or ())
    if not missing:
        return ""
    return _("该插件声明的依赖未安装：{0}").format("、".join(missing))


def plugin_needs_dependency_install(status: Any) -> bool:
    """该插件是否存在**缺失**依赖（供 GUI 决定是否画徽标/是否给出安装入口）。"""
    if status is None:
        return False
    return bool(getattr(status, "missing", ()) or ())


#: 永不折叠项的标签（§10.5）：这些信息必须默认可见，**不得**进入折叠区。
NEVER_FOLDED_LABELS: tuple[str, ...] = (_("风险"), _("审核状态"), _("执行模式"))


def _technical_details(entry: dict[str, Any]) -> list[tuple[str, str]]:
    """可折叠区的内容：技术标识与完整清单（默认隐藏，用户主动展开）。

    ★ 判据（§10.5 门禁化）：折叠区只放技术细节；`NEVER_FOLDED_LABELS` 里的
      「永不折叠」项**必须留在折叠区外**（它们由 `_badges`/capabilities 呈现）。
    """
    mapping: list[tuple[str, Any]] = [
        (_("插件 ID"), entry.get("id")),
        (_("包清单哈希"), entry.get("package_manifest_sha256")),
        (_("许可证"), entry.get("license")),
        (_("兼容约束"), entry.get("compatible_core")),
        (_("完整权限"), "、".join(_entry_strings(entry, "permissions"))),
        (_("允许域名"), "、".join(_entry_strings(entry, "domains"))),
    ]
    return [(label, str(value)) for label, value in mapping if str(value or "").strip()]


def _install_block_reason(
    entry: dict[str, Any],
    catalog: dict[str, Any] | None = None,
    plugin_id: str | None = None,
) -> str:
    compatibility, detail = _compatibility(entry)
    if compatibility in {"incompatible", "blocked"}:
        return detail
    if "ui" in _entry_plugin_types(entry):
        return _("原生 UI 插件仅允许作为受信任本地插件使用，不能从市场安装")
    # G2 条目级吊销（P0-2）：与安装裁决同口径，入口即阻断，不进入安装流程。
    revoked = entry.get("revoked")
    if revoked:
        reason = revoked.get("reason", "") if isinstance(revoked, dict) else str(revoked)
        return _("插件已被吊销") + (f"：{reason}" if reason else "")
    target_version = str(entry.get("version", ""))
    if target_version and target_version in (entry.get("revoked_versions") or []):
        return _("版本 {version} 已被吊销").format(version=target_version)
    # 目录顶层墓碑（P0-2）：已下架条目在展示层即禁用安装按钮/动作。
    if catalog and plugin_id:
        tomb = _tombstone_reason(catalog, plugin_id)
        if tomb:
            return tomb
    return ""


# ---------------------------------------------------------------------------
# 安装失败原因链（P0：安装失败给「原因链」而非原始异常）
#
# 由来：`_on_install_error` 此前只取异常**第一行**塞进一个会消失的 Toast ——
# market_client 在明确的阶段抛**有语义**的异常（PermissionError=验签/安全校验、
# FileNotFoundError=读取、KeyError=目录条目、ValueError=解析），但用户永远看不到
# 「卡在哪一步、为什么、该做什么」，也拿不到可复制的细节。
#
# 判据是**确定性**的：按 market_client 各阶段抛出的异常类型与文案前缀归类；
# 并沿 `__cause__` / `__context__` 走完整链路（网络错误常被包在最外层）。
# ---------------------------------------------------------------------------

_INSTALL_FAILURE_RULES: tuple[tuple[str, str, str, str], ...] = (
    # (判据子串, 阶段, 人话结论, 可行动建议)
    ("非法插件 ID", "参数校验", _("插件 ID 不合法"), _("通常是目录数据问题；刷新目录后重试，若仍出现请反馈")),
    ("无法读取资源", "下载/读取", _("无法读取市场资源"), _("检查网络与代理设置后重试；离线环境请用本地安装路径")),
    ("catalog.json 签名校验失败", "目录验签", _("市场目录签名校验失败"), _("fail-closed 安全行为：确认市场来源可信后再试；不要尝试绕过")),
    ("catalog.json 解析失败", "目录解析", _("市场目录格式无效"), _("市场侧数据可能已损坏，稍后刷新重试")),
    ("缺少 plugins 数组", "目录解析", _("市场目录缺少插件清单"), _("市场侧数据可能已损坏，稍后刷新重试")),
    ("catalog 中无此插件", "目录条目", _("目录中已无此插件"), _("刷新目录后重新选择；该插件可能已被下架")),
    ("市场 package manifest", "包校验", _("插件包清单校验失败"), _("fail-closed 安全行为：包与目录声明不一致，请反馈给发布者")),
    ("市场包", "包校验", _("插件包校验失败"), _("fail-closed 安全行为：包与目录声明不一致，请反馈给发布者")),
    ("签名校验失败", "插件验签", _("插件签名校验失败"), _("fail-closed 安全行为：包可能被篡改；不要重试绕过，请反馈给发布者")),
    ("下载校验失败", "下载哈希校验", _("下载内容与目录不符"), _("fail-closed 安全行为：包可能被篡改或已过期；刷新目录后重试")),
)

_STAGE_RULES: tuple[tuple[type[BaseException], str, str, str], ...] = (
    (PermissionError, "安全校验", _("安全校验未通过"), _("fail-closed 安全行为：安装被拒绝；确认来源可信，不要尝试绕过")),
    (KeyError, "目录条目", _("目录中找不到该插件"), _("刷新目录后重新选择")),
    (FileNotFoundError, "下载/读取", _("无法读取市场资源"), _("检查网络与代理设置后重试")),
    (TimeoutError, "网络", _("连接市场超时"), _("检查网络后重试；离线环境请用本地安装路径")),
    (ConnectionError, "网络", _("连接市场失败"), _("检查网络后重试；离线环境请用本地安装路径")),
    (ValueError, "解析/格式", _("市场数据解析失败"), _("市场侧数据可能无效，稍后刷新重试")),
)


def _classify_failure_text(message: str) -> dict[str, str] | None:
    for needle, stage, summary, advice in _INSTALL_FAILURE_RULES:
        if needle in message:
            return {"stage": stage, "summary": summary, "advice": advice}
    return None


def _classify_failure_type(exc: BaseException) -> dict[str, str] | None:
    for exc_type, stage, summary, advice in _STAGE_RULES:
        if isinstance(exc, exc_type):
            return {"stage": stage, "summary": summary, "advice": advice}
    return None


def install_failure_chain(exc: BaseException) -> dict[str, Any]:
    """把安装异常整理成**结构化原因链**（无 Qt 依赖，可独立单测）。

    返回::

        {
          "stage": "插件验签",                # 最外层归类到的阶段
          "summary": "插件签名校验失败",       # 一句人话结论
          "advice": "……",                    # 可行动建议
          "detail": "……",                    # 完整链路的可复制文本
          "chain": [                          # 每一环：类型 + 消息
            {"type": "PermissionError", "message": "..."},
            ...
          ],
        }
    """
    chain: list[dict[str, str]] = []
    links: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        links.append(current)
        chain.append({"type": type(current).__name__, "message": str(current)})
        current = current.__cause__ or current.__context__
    detail = "\n".join(f"{index + 1}. {item['type']}: {item['message']}" for index, item in enumerate(chain))

    # 分类顺序：**文本规则最具体**（逐环找，外层优先）；其次**类型规则由内向外**取根因
    # —— 否则「外层 ValueError 包装内层 TimeoutError」会被误判成「解析失败」而非「网络」。
    classified: dict[str, str] | None = None
    for link in links:
        classified = _classify_failure_text(str(link))
        if classified is not None:
            break
    if classified is None:
        for link in reversed(links):
            classified = _classify_failure_type(link)
            if classified is not None:
                break
    if classified is None:
        classified = {
            "stage": _("安装"),
            "summary": str(exc).splitlines()[0] if str(exc).strip() else type(exc).__name__,
            "advice": _("查看详细信息确认原因；可重试一次，若仍失败请附带详情反馈"),
        }
    return {
        "stage": classified["stage"],
        "summary": classified["summary"],
        "advice": classified["advice"],
        "detail": detail or type(exc).__name__,
        "chain": chain,
    }


def parse_install_failure(message: str) -> dict[str, Any] | None:
    """解析 worker 的失败信号：结构化原因链（JSON）或旧格式纯文本。"""
    import json as _json

    text = (message or "").strip()
    if not text.startswith("{"):
        return None
    try:
        payload = _json.loads(text)
    except _json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) and "chain" in payload else None


def _install_review_text(entry: dict[str, Any]) -> str:
    plugin_types = _entry_plugin_types(entry)
    type_text = ", ".join(_TYPE_LABELS.get(item, item) for item in plugin_types) or _("未知")
    mode = str(entry.get("execution_mode") or "subprocess")
    mode_text = _("隔离子进程") if mode == "subprocess" else _("进程内（高风险）")
    permissions = list(_entry_strings(entry, "permissions"))
    domains = list(_entry_strings(entry, "domains"))
    return _(
        "插件：{0}\n运行扩展点：{1}\n执行模式：{2}\n请求权限：{3}\n允许域名：{4}\n\n"
        "安装仅下载并验签；启用这些权限时仍需在项目插件管理中逐项批准。"
    ).format(
        entry.get("name") or entry.get("id") or "—",
        type_text,
        mode_text,
        ", ".join(permissions) if permissions else _("无"),
        ", ".join(domains) if domains else _("无"),
    )


def _market_egress(project_root: Path, app_config: Any | None = None) -> Any:
    """Lazily build a shared EgressBroker for curated plugin-market traffic.

    The marketplace downloads third-party signed plugins; those requests must
    cross the same policy/budget/audit boundary as every other network egress,
    not ride a raw urllib call.

    提供 ``app_config`` 时**以用户项目配置为基准**（#74 §1/§4）：市场的
    ``http.proxy``／``allow_private_network``／``egress.*`` 与任务抓取同源，
    不再读死内置 ``DEFAULTS``。只强制打开 ``egress.audit`` —— 第三方插件下载
    始终留痕，这一条不交给用户配置决定。
    """
    import copy

    from ...core.config import DEFAULTS, AppConfig, deep_merge
    from ...security.egress import EgressBroker

    if app_config is not None and hasattr(app_config, "section"):
        raw = copy.deepcopy(app_config.raw)
        egress_cfg = raw.setdefault("egress", {})
        if isinstance(egress_cfg, dict):
            egress_cfg["audit"] = True
        return EgressBroker(
            AppConfig(app_config.path, app_config.root, raw, app_config.workspace)
        )

    # 无项目配置（独立打开市场/测试）时退回内置默认：它只限制私网目标并记账。
    raw = deep_merge(dict(DEFAULTS), {"egress": {"audit": True}})
    raw.setdefault("project", {"name": "plugin-market", "workspace": str(project_root)})
    config = AppConfig(Path("<plugin-market>"), project_root, raw, project_root)
    return EgressBroker(config)


def pre_submit_blockers(plugin_dir: str | Path) -> list[str]:
    """投稿前本地门禁自查：返回市场侧会硬拒的条目（空列表 = 可提交）。

    市场投稿校验器的门 1/门 3 与主仓 ``plugin_audit`` 同源；投稿路径此前直接
    ``build_plugin_submission`` 打包上传，作者要等市场 CI 才被告知缺
    ``PLUGIN_METADATA.dependencies`` 之类的必填项。这里只看 error 级（warning 不拦）。
    """
    from ...plugins.plugin_audit import audit_local_plugin_full

    result = audit_local_plugin_full(Path(plugin_dir))
    return [f"{f.code}: {f.message}" for f in result.findings if f.level == "error"]
