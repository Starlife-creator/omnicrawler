"""统一 JSON 输出 envelope —— 让每个命令都能被 agent 可靠消费。

## 为什么需要（2026-11-23 调研结论）

clig.dev：「Anything that is machine readable should also go to `stdout`」。
而实测本项目 **55 个命令里只有 3 个支持 `--json`**（后加全局后 8 个 handler
真正读它）。对其它命令，agent 只能解析中文日志 —— 既脆弱又浪费上下文。

## 设计（借鉴 tooli 的 envelope，按本项目需要裁剪）

```json
{
  "ok": true,
  "command": "status",
  "exit_code": 0,
  "output": "原始人读文本（原样保留）",
  "error": null
}
```

失败时：

```json
{
  "ok": false,
  "command": "run",
  "exit_code": 1,
  "output": "...",
  "error": {
    "message": "配置缺少入口 URL",
    "suggestion": "在 source.seeds 中至少填写一个网址",
    "is_retryable": false
  }
}
```

**`is_retryable` 是关键字段**：agent 据此决定「原样重试 / 改输入 / 放弃」。
此前没有这个信息，agent 只能盲目重试。

## 为什么 `output` 保留原始文本而不是全结构化

真正的结构化需要每个 handler 自己定义字段（`status` 有任务状态、`export`
有导出计数……）。在 56 个 handler 上一次性做完风险太高，且会改变现有
用户可见输出。折中是：**envelope 保证「成败可机读」，内容暂留文本**，
由各 handler 逐步升级（已升级的会输出自己的 JSON，本模块检测到就透传）。

## 边界

* **不改 stdout 的正文语义**：`output` 就是原来会打到 stdout 的内容。
  人在终端看到的仍是它（不带 envelope 时）。
* 只在 `--json` 时启用；缺省行为完全不变。
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import sys
from typing import Any

#: **结构化退出原因**（稳定枚举）→ (原样重试是否可能成功, 给 agent 的下一步)。
#:
#: ★ 2026-12-05：`error.type` 此前**恒为 `"CommandExitError"`** —— agent 拿不到
#:   任何可分支的类型，只能去读 `output` 里的中文日志。而 `_suggest` /
#:   `_is_retryable` 正是靠**中文关键词**（"429" / "超时" / "凭据"…）推断的：
#:
#:   * 输出里出现「429」但实为**站点永久拒绝**（robots 之外的 WAF 规则）
#:     ⇒ `is_retryable: true`，agent **无限重试**；
#:   * 输出无关键词但确为**临时失败**（磁盘短暂被占、SQLite 锁）
#:     ⇒ `false`，agent 放弃，而原样重试本会成功；
#:   * **任何一句中文文案改写都会静默改变 agent 行为，没有测试会红。**
#:
#:   判据（与 memory/MEMORY.md 同一条）：**凡是从错误消息里找关键词来判断
#:   类型的代码，都是等待失效的代码。有结构化字段就用字段。**
#:
#: ## 稳定性承诺（这是给 agent 的契约）
#:
#: * 键**只增不改**：已发布的 reason 语义不变、不会改名、不会删除；
#: * 值（`retryable` / `suggestion`）可以改，但改 `retryable` 属于**行为变更**，
#:   必须走版本说明；
#: * 未知 reason 的消费者应当按「不可重试 + 读 output」处理（保守方向）。
#:
#: 新增 reason 必须同时改这里、`docs/AGENT_GUIDE.md` 与守卫
#: `tests/unit/cli/test_handler_exit_reasons.py`（枚举成员表）。
REASON_TABLE: dict[str, tuple[bool, str]] = {
    "policy_blocked": (
        False,
        "本次运行有地址被安全策略或 robots 拦住；这是配置与范围的结果，"
        "原样重试不会变。运行 omnicrawler security-report 查看拦截明细",
    ),
    "collection_contract_mismatch": (
        False,
        "本地 JSON 没有通过任务声明的顶层标记或对象数组校验，本轮未发布。请核对文件或任务规则；上次交付未被替换。",
    ),
    "resource_limit": (
        False,
        "工作区在发布前未通过空间检查，已保留旧交付。请检查工作区上限和本轮终态，不要覆盖原工作区。",
    ),
    "browser_navigation_incomplete": (
        False,
        "浏览器未在导航时限内完成 load；页面仍待处理，未发布部分结果。确认页面可完整加载后，若无未交付的记录可用 resume；若因有未交付记录而拒绝续跑，请保留原工作区，并在新工作区完整运行。",
    ),
    "budget_exhausted": (
        False,
        "任务已达到网络请求 / 流量 / 并发 / 时长 / 费用预算；"
        "调整预算或缩小范围后重跑，原样重试不会变",
    ),
    "credential_missing": (
        False,
        "先检查凭据与登录态；缺少凭据时原样重试不会成功",
    ),
    "transient_network": (
        True,
        "网络 / 超时 / 限流类临时失败；原样重试可能成功（建议退避后重试）",
    ),
    "resource_busy": (
        True,
        "资源暂时被占用（文件锁 / SQLite 锁 / 磁盘短暂被占）；原样重试可能成功",
    ),
    "workspace_create_denied": (
        False,
        "请确认当前用户有权创建并写入工作区，或选择已有权限的可写工作区；修正后再重试。",
    ),
    "disk_full": (
        False,
        "磁盘空间不足；先释放空间再重试，原样重试不会成功",
    ),
    "config_invalid": (
        False,
        "参数或配置不合法；先修输入再重试，原样重试不会成功",
    ),
    "plugin_missing": (
        False,
        "所需插件未安装；在「OmniCrawler 市场」安装后重试，原样重试不会成功",
    ),
    "plugin_invalid": (
        False,
        "插件自检未通过（许可 / 凭据 / 沙箱）；"
        "按 omnicrawler plugins audit 的明细修复后重试",
    ),
    "dependency_missing": (
        False,
        "本机缺少所需运行时或依赖；安装后重试，原样重试不会成功",
    ),
    "component_invalid": (
        False,
        "组件清单或哈希校验未通过；重新装配组件后重试，原样重试不会成功",
    ),
    "download_failed": (
        True,
        "上游下载失败；原样重试可能成功（建议稍后重试或换一个上游源）",
    ),
    "cancelled": (
        False,
        "任务已被取消；用 omnicrawler resume 继续，原样重试不会自动恢复",
    ),
    "update_available": (
        False,
        "有可用更新（这不是失败）；确认后运行 omnicrawler self-update apply --apply 安装",
    ),
    "runtime_integrity": (
        False,
        "运行时完整性校验未通过（清单缺失 / 文件哈希不符 / 出现未知文件）；"
        "重新安装或重新生成清单后重试，原样重试不会成功",
    ),
    "internal_error": (
        False,
        "未分类的内部失败；请看 output 与 omnicrawler doctor，原样重试未必成功",
    ),
}

#: 全部合法 reason（守卫与文档的唯一真源）。
EXIT_REASONS: frozenset[str] = frozenset(REASON_TABLE)

_logger = logging.getLogger(__name__)


#: 异常**类名** → reason（结构化判据，不是消息关键词）。
#:
#: ★ 为什么按键名而不是按消息：类名是稳定的结构化标识，消息文案会随时被改写。
#:   「从错误消息里找关键词来判断类型」正是本次要消灭的东西。
#:
#: ★ 为什么不用 `isinstance`：那会让 `_json_envelope` 依赖 `core.errors`，
#:   既引入导包顺序问题，也让第三方插件抛的同名异常失效。类名映射对两者都成立。
#:   守卫 `tests/unit/cli/test_handler_exit_reasons.py` 会核对
#:   **每个键都真的存在于 `core.errors` 或内置异常里**，防止这张表腐烂。
EXCEPTION_NAME_REASONS: dict[str, str] = {
    "TimeoutError": "transient_network",
    "ConnectionError": "transient_network",
    "ConnectionResetError": "transient_network",
    "ConnectionRefusedError": "transient_network",
    "TransientFetchError": "transient_network",
    "PolicyBlockedError": "policy_blocked",
    "EgressDisabledError": "policy_blocked",
    "CredentialScopeError": "policy_blocked",
    "AIPrivacyBlockedError": "policy_blocked",
    "TaskStoppedError": "cancelled",
    "EgressBudgetExceededError": "budget_exhausted",
    "SearchQueryError": "config_invalid",
    "LoginFailedError": "credential_missing",
    "SessionExpiredError": "credential_missing",
    "ConfigParseError": "config_invalid",
    "MigrationTargetError": "config_invalid",
    "WorkspaceCreateDeniedError": "workspace_create_denied",
    "SelectorSyntaxError": "config_invalid",
    "ResponseTooLargeError": "config_invalid",
    "TemplateValidationError": "config_invalid",
    "BrowserEngineError": "dependency_missing",
    "ModuleNotFoundError": "dependency_missing",
}


def reason_from_exception_chain(exc: BaseException, default: str) -> str:
    """沿 `__cause__` / `__context__` 链找**结构化** reason，找不到返回 `default`。

    用于「一个异常类覆盖多种成因」的退出点（例如 `RecipeInstallError` 既可能是
    出口策略拦截、也可能是哈希不符）。链上第一个能对上类名的异常决定 reason；
    走完整条链都没有已知类名时返回 `default` —— **不猜**。
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        mapped = EXCEPTION_NAME_REASONS.get(type(current).__name__)
        if mapped is not None:
            return mapped
        current = current.__cause__ or current.__context__
    return default


#: 命令自己以非零码退出、但**没有抛异常** 时代表它的异常。
#:
#: ★ 2026-12-03：此前这种情形被合成成一个**裸 `RuntimeError`**，
#:   而 `_is_retryable` 对 `RuntimeError` 的默认推断是「可重试」、`_suggest` 的
#:   默认建议是「跑 doctor」。于是：一次**安全策略拦截**（私有地址 /
#:   超出种子站点）会告诉 agent「原样重试可能成功」 —— 而重试永远一样。
#:
#:   实测：`http://10.0.0.1/internal` 返回 `is_retryable: true`，
#:   建议「运行 omnicrawler doctor 诊断环境」—— 而真正的下一步写在
#:   `output` 里（「被安全策略或 robots 拦住」+「security-report」）。
#:
#:   判据：**不知道能不能重试时，不应该默认说能。**
#:
#: ★ 2026-12-05：新增 `reason` / `retryable` / `suggestion` 三个**结构化**字段，
#:   由 handler 在退出前显式声明。有 `reason` 时 `_suggest` / `_is_retryable`
#:   直接查 :data:`REASON_TABLE`，**不再看 output 里的中文关键词**；
#:   没有 `reason` 时保留关键词兜底（渐进迁移），并打 WARNING 留痕。
class CommandExitError(RuntimeError):
    """命令以非零码退出（但没有抛异常）。

    它自带足够的信息让 envelope 给出**真的**建议与可重试性，
    而不是推测。命令自己输出的`output`也一并带上（它往往已经
    写清了下一步）。

    `reason` 必须是 :data:`EXIT_REASONS` 里的成员；不在枚举内时按
    「未标注」处理（关键词兜底 + WARNING），**不抛异常** ——
    宁可降级也不要让一个 typo 把命令炸掉。静态守卫
    `tests/unit/cli/test_handler_exit_reasons.py` 会在 CI 里把这种 typo 判红。
    """

    def __init__(
        self,
        exit_code: int,
        output: str = "",
        *,
        reason: str | None = None,
        retryable: bool | None = None,
        suggestion: str | None = None,
    ) -> None:
        super().__init__(f"命令以 {exit_code} 退出")
        self.exit_code = exit_code
        self.output = output
        self.reason = reason
        if retryable is not None:
            self.retryable = retryable
        if suggestion is not None:
            self.suggestion = suggestion

    @classmethod
    def from_system_exit(
        cls, code: int, output: str, stop: BaseException,
    ) -> CommandExitError:
        """从 handler 抛出的 `SystemExit` 上把结构化字段搬到 envelope 异常上。

        handler 用 :func:`command_exit` 声明的 `reason` 挂在
        `stop.__cause__` 上（一个 :class:`ExitReasonError`）；这里是唯一的搬运点。
        """
        cause = stop.__cause__
        return cls(
            code,
            output,
            reason=getattr(cause, "reason", None),
            retryable=getattr(cause, "retryable", None),
            suggestion=getattr(cause, "suggestion", None),
        )


class ExitReasonError(Exception):
    """handler 退出点的**结构化原因载体**。

    ## 为什么用 `raise SystemExit(code) from command_exit(reason=...)` 而不是
    ## 自定义一个 `SystemExit` 子类

    实测（2026-12-05）两种形态的**运行时行为完全一致**：

    | 形态 | 退出码 | stderr | `check_agent_surface` 提取到码值 |
    |---|---|---|---|
    | `raise SystemExit(2)` | 2 | 空 | ✅ |
    | `raise SystemExit(2) from <Exception>` | 2 | **空** | ✅（`ast.Raise.exc` 仍是 `SystemExit(2)`）|

    而 `tools/gates/check_agent_surface.py` 用 AST 找 `raise SystemExit(<int literal>)`
    来产出 `observed_exit_codes` —— 那个文件**不在本任务的写作用域内**。
    所以选 `from` 形态：既拿到结构化 reason，又**不破坏既有契约提取**。

    ★ `__cause__` 必须是 `BaseException` 子类（实测 `from <普通对象>` 会抛
      `TypeError: exception causes must derive from BaseException`），所以本类继承
      `Exception` 而非用 dataclass。

    ★ 未捕获时**不打印**任何东西（实测 stderr 为空）—— 不污染人读输出。
    """

    def __init__(
        self,
        reason: str,
        *,
        retryable: bool | None = None,
        suggestion: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.suggestion = suggestion


def command_exit(
    *,
    reason: str,
    retryable: bool | None = None,
    suggestion: str | None = None,
) -> ExitReasonError:
    """给非零退出点声明**结构化 reason**：`raise SystemExit(code) from command_exit(reason="…")`。

    `reason` 必须是 :data:`EXIT_REASONS` 的成员。静态守卫
    `tests/unit/cli/test_handler_exit_reasons.py` 遍历 handler 的全部退出点，
    要求「没有 reason 的退出必须落在带到期日的白名单里」—— 漏标当场变红。
    """
    return ExitReasonError(reason, retryable=retryable, suggestion=suggestion)


def _reason_of(exc: BaseException) -> str | None:
    """取**合法**的结构化 reason；未标注或不在枚举内都返回 None。"""
    reason = getattr(exc, "reason", None)
    if not isinstance(reason, str) or not reason:
        return EXCEPTION_NAME_REASONS.get(type(exc).__name__)
    if reason not in REASON_TABLE:
        _logger.warning(
            "退出原因 %r 不在 EXIT_REASONS 里，按未标注处理（关键词兜底）。"
            "请改用枚举成员，或在 REASON_TABLE / docs/AGENT_GUIDE.md 里登记它",
            reason,
        )
        return None
    return reason


def _warn_unlabeled_once(exc: BaseException) -> None:
    """未标注 reason 的退出走关键词兜底时**留痕**（每个异常实例只打一次）。"""
    if getattr(exc, "_unlabeled_warned", False):
        return
    try:
        exc._unlabeled_warned = True  # type: ignore[attr-defined]
    except AttributeError:  # pragma: no cover - 极少数异常类型不可写属性
        pass
    _logger.warning(
        "命令以 %s 退出但未声明结构化 reason：正在用 output 里的中文关键词推断"
        "可重试性/建议（渐进迁移兜底）。请在该退出点改用 "
        "raise SystemExit(code) from command_exit(reason=...)",
        getattr(exc, "exit_code", "?"),
    )


#: 判定「不可重试」的异常类型名（改输入才能解决）。
_INPUT_ERRORS = frozenset({"ValueError", "KeyError", "TypeError", "AttributeError"})


#: `output` 里出现这些词时，说明命令**自己已经写明了**原因与下一步。
#: **确实可重试**的线索（网络/超时/临时性）—— 只有这些才说 True。
#:
#: ★ 2026-12-05：这两张表降级为**未标注 handler 的兜底**。
#:   有 `reason` 时它们**不参与判断**；走到这里说明该退出点漏标了，
#:   会同时打一条 WARNING（见 :func:`_warn_unlabeled_once`）。
_RETRYABLE_OUTPUT_HINTS = ("超时", "Timeout", "连接失败", "Connection", "限流", "429", "稍后重试")
_OUTPUT_HINTS = (
    ("security-report", "本次运行有地址被安全策略或 robots 拦住；"
                       "这是**配置与范围**的结果，原样重试不会变"),
    ("凭据", "先检查凭据与登录态；缺少凭据时原样重试不会成功"),
)


def _suggest(exc: BaseException) -> str:
    """给出可执行的下一步（与 `_print_error_hint` 同源思路）。

    ★★ 2026-12-03：**优先用异常自带的 `suggestion`**。

    `core/errors.py` 里每个 `OmniCrawlError` 子类都已经声明了自己的
    `suggestion` 与 `retryable`（如 `ConfigParseError` ⇒「请检查 YAML 缩进…或运行
    omnicrawler validate」）。但这里从来不看它，一律按**类名**猜：

        ConfigParseError       -> "运行 omnicrawler doctor 诊断环境"
        SelectorSyntaxError    -> "运行 omnicrawler doctor 诊断环境"
        ResponseTooLargeError  -> "运行 omnicrawler doctor 诊断环境"

    三个建议**全错**，而正确答案就写在异常类上。同一件事写两遍，
    写在类里的那份从来没生效。

    判据：**能自己说清楚的异常，不要替它猜。**

    ★ 2026-12-05：结构化 `reason` **优先于一切**（包括异常自带的 `suggestion`），
    因为 `reason` 查表得到的建议与可重试性是**成对**的 —— 只用一半会出现
    「说不可重试、却建议原样重试」这种自相矛盾。
    """
    reason = _reason_of(exc)
    if reason is not None:
        declared = getattr(exc, "suggestion", None)
        if isinstance(declared, str) and declared.strip():
            return declared.strip()
        return REASON_TABLE[reason][1]
    declared = getattr(exc, "suggestion", None)
    if isinstance(declared, str) and declared.strip():
        return declared.strip()
    name = type(exc).__name__
    if name == "FileNotFoundError":
        return "确认路径存在，或运行 omnicrawler init 创建配置"
    if name == "PermissionError":
        filename = getattr(exc, "filename", None)
        if filename:
            return f"确认 {filename} 可读写（只读介质请解压到可写位置）"
        return "确认目标站点允许访问，或检查网络策略"
    if name in _INPUT_ERRORS:
        return "修正参数或配置后重试（此类失败重试原样输入不会成功）"
    # ★ 2026-11-24：「插件未安装」抛的是 `RuntimeError`，落到默认分支后
    # 被建议「运行 doctor 诊断环境」—— 而它有一个**明确的解决方案**（装插件），
    # doctor 帮不上忙。按消息识别比按类型识别更准。
    message = str(exc)
    if "插件" in message and "未安装" in message:
        return "在「OmniCrawler 市场」安装所需插件后重试（此类失败改输入即可解决）"
    # ★ 命令自己以非零码退出**且没有声明 reason**：它的 output 里往往已经
    #   写明了判断与下一步。先从 output 里认出具体原因，认不出才落兜底。
    #   （有 reason 的情形在函数开头已经查表返回，走不到这里。）
    if isinstance(exc, CommandExitError):
        _warn_unlabeled_once(exc)
        for token, hint in _OUTPUT_HINTS:
            if token in exc.output:
                return hint
        return "看 output 里的「判断：/下一步：」两行；那是本次运行的实际结论"
    return "运行 omnicrawler doctor 诊断环境，或用 --log-level DEBUG 复现"


def _is_retryable(exc: BaseException) -> bool:
    """原样重试是否可能成功。

    输入类错误（ValueError/KeyError/…）**不可重试** —— 必须改输入；
    网络/超时/系统资源类**可重试**。
    """
    # ★ 2026-12-03：**优先用异常自带的 `retryable`**。
    #
    #   `core/errors.py` 里每个 `OmniCrawlError` 子类都声明了自己的
    #   `retryable`，而这里从来不看它 —— 于是**八个类全部判错**：
    #
    #       ConfigParseError        声明 False → 推断 True
    #       SelectorSyntaxError     声明 False → 推断 True
    #       PolicyBlockedError      声明 False → 推断 True
    #       …（共 8 个，只有 TransientFetchError 恰好对上）
    #
    #   后果：agent 被告知「原样重试可能成功」，而那些都是**改输入才能解决**的。
    #
    # ★ 2026-12-05：结构化 `reason` 优先 —— 有它就不再读 output 里的中文关键词。
    #   这是本次改动的**核心判据**：把「从错误消息里找关键词来判断类型」换成
    #   「有结构化字段就用字段」。关键词兜底保留（漏标的 handler 仍能工作），
    #   但会打 WARNING 留痕，且守卫会让**新增**的漏标当场变红。
    reason = _reason_of(exc)
    if reason is not None:
        declared = getattr(exc, "retryable", None)
        if isinstance(declared, bool):
            return declared
        return REASON_TABLE[reason][0]
    declared = getattr(exc, "retryable", None)
    if isinstance(declared, bool):
        return declared
    name = type(exc).__name__
    if name in _INPUT_ERRORS:
        return False
    if name in {"FileNotFoundError", "IsADirectoryError"}:
        return False
    # ★ 「命令以非零码退出」且**没有声明 reason** ⇒ 我们只能从 output 推断。
    #   这是渐进迁移的兜底：未标注时仍按关键词判，且**留痕**。
    if isinstance(exc, CommandExitError):
        _warn_unlabeled_once(exc)
        return any(token in exc.output for token in _RETRYABLE_OUTPUT_HINTS)
    return True


def _passthrough(captured: str, exit_error: CommandExitError | None = None) -> bool:
    """若 `captured` 本身已是合法 JSON 对象，原样打到 stdout 并返回 True。

    判定放宽到「以 `{` 开头」即可 —— `json.loads` 自己容忍首尾空白。
     早先要求 `endswith("}")`，遇到带尾随换行的输出就判不过。
    """
    stripped = (captured or "").strip()
    if not stripped.startswith("{"):
        return False
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return False
    if exit_error is not None and (reason := _reason_of(exit_error)) is not None:
        payload["exit_reason"] = {
            "reason": reason,
            "suggestion": _suggest(exit_error),
            "is_retryable": _is_retryable(exit_error),
        }
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(stripped)
    return True


def build_payload(
    command: str,
    *,
    ok: bool,
    output: str,
    exit_code: int,
    exc: BaseException | None = None,
    is_retryable: bool | None = None,
) -> dict[str, Any]:
    """构造 envelope。失败时带 `error` 三件套（message / suggestion / is_retryable）。

    ``is_retryable`` 可显式覆盖：类型推断对**通用异常类型**（``RuntimeError`` 之类）
    只能说「默认可重试」，而有些具体原因明明不可重试 —— 例如「插件未安装」，
    原样重试永远不会成功。那种情形由调用方显式指定 ``False``，
    比让 agent 照着类型名猜要可靠。
    """
    payload: dict[str, Any] = {
        "ok": ok,
        "command": command,
        "exit_code": exit_code,
        "output": output,
        "error": None,
    }
    if exc is not None:
        payload["error"] = {
            "type": type(exc).__name__,
            # ★ 2026-12-05：`reason` 是给 agent 的**分支依据**。
            #   它是 `None` 表示「该退出点尚未标注」—— 消费者应当
            #   退回读 output / suggestion，而不是假定它属于某个已知类。
            "reason": _reason_of(exc),
            "message": str(exc) or type(exc).__name__,
            "suggestion": _suggest(exc),
            "is_retryable": _is_retryable(exc) if is_retryable is None else is_retryable,
        }
    return payload


def run_with_envelope(command: str, handler: Any, args: argparse.Namespace) -> int:
    """执行 handler 并把结果包成 JSON 写到 stdout。

    返回退出码（调用方决定是否 `raise SystemExit`）。
    """
    buffer = io.StringIO()
    exc: BaseException | None = None
    try:
        with contextlib.redirect_stdout(buffer):
            handler(args)
    except SystemExit as stop:
        code = stop.code if isinstance(stop.code, int) else (0 if stop.code is None else 1)
        captured = buffer.getvalue()
        # **同样先试透传**：很多 handler 正常结束时会 `raise SystemExit(0)`，
        # 而它们可能已经输出了自己的 JSON。早先这里直接套 envelope，
        # 结果把 `capabilities` 的整段 JSON 塞进了 `output` 字符串
        # （agent 得多解析一层）。
        exit_error = CommandExitError.from_system_exit(code, captured, stop) if code else None
        if _passthrough(captured, exit_error):
            raise
        if not captured and code == 0:
            payload = build_payload(command, ok=True, output="", exit_code=0)
        else:
            # ★ 2026-12-05：把 handler 用 `command_exit()` 声明的结构化
            #   reason 从 SystemExit 搬到 envelope 异常上 —— 此前这里合成的是
            #   一个不带 reason 的 `CommandExitError`，于是 `error.type` 恒为
            #   `"CommandExitError"`，agent 拿不到任何可分支的类型。
            payload = build_payload(
                command, ok=(code == 0), output=captured, exit_code=code,
                exc=exit_error,
            )
        print(json.dumps(payload, ensure_ascii=False))
        raise
    except BaseException as error:  # noqa: BLE001 - 要如实包进 envelope
        exc = error

    captured = buffer.getvalue()
    if _passthrough(captured):
        return 0 if exc is None else 1
    # 命令自己已输出结构化 JSON ⇒ **原样透传**，不再套一层 envelope。
    #
    # 判定要宽松：`json.loads` 本身就能容忍首尾空白，所以只要求「以 { 开头」，
    # 不要求 `endswith("}")` —— 早先用了后者，遇到带尾随换行/空格的输出就
    # 判不过，把整段 JSON 塞进了 envelope 的 `output` 字符串里（2026-11-23
    # 实测 `capabilities` 就是这样，agent 得多解析一层）。
    if exc is None:
        print(json.dumps(
            build_payload(command, ok=True, output=captured, exit_code=0),
            ensure_ascii=False,
        ))
        return 0

    # ★ 2026-12-03：退出码取异常自带的 `exit_code`（默认 1）。
    #
    #   此前这里写死 1，于是「配置校验失败」的 envelope 也说 `exit_code: 1` ——
    #   而契约写着 2。envelope 与进程实际退出码必须一致（已有守卫），
    #   所以两边都要从同一个源取值。
    code = int(getattr(exc, "exit_code", 1))
    print(json.dumps(
        build_payload(command, ok=False, output=captured, exit_code=code, exc=exc),
        ensure_ascii=False,
    ), file=sys.stdout)
    return code
