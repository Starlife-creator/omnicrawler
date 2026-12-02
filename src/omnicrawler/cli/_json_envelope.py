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
import sys
from typing import Any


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
class CommandExitError(RuntimeError):
    """命令以非零码退出（但没有抛异常）。

    它自带足够的信息让 envelope 给出**真的**建议与可重试性，
    而不是推测。命令自己输出的`output`也一并带上（它往往已经
    写清了下一步）。
    """

    def __init__(self, exit_code: int, output: str = "") -> None:
        super().__init__(f"命令以 {exit_code} 退出")
        self.exit_code = exit_code
        self.output = output

#: 判定「不可重试」的异常类型名（改输入才能解决）。
_INPUT_ERRORS = frozenset({"ValueError", "KeyError", "TypeError", "AttributeError"})


#: `output` 里出现这些词时，说明命令**自己已经写明了**原因与下一步。
#: **确实可重试**的线索（网络/超时/临时性）—— 只有这些才说 True。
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
    """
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
    # ★ 命令自己以非零码退出：它的 output 里往往已经写明了判断与下一步。
    #   先从 output 里认出具体原因，认不出才落 doctor 兜底。
    if isinstance(exc, CommandExitError):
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
    declared = getattr(exc, "retryable", None)
    if isinstance(declared, bool):
        return declared
    name = type(exc).__name__
    if name in _INPUT_ERRORS:
        return False
    if name in {"FileNotFoundError", "IsADirectoryError"}:
        return False
    # ★ 「命令以非零码退出」是**我们不知道原因**。
    #   不知道的时候不应该默认说「能重试」—— 一次安全策略拦截
    #   会被告知「原样重试可能成功」，而重试永远一样。
    #   确实可重试的（网络/超时）白名单在下面。
    if isinstance(exc, CommandExitError):
        return any(token in exc.output for token in _RETRYABLE_OUTPUT_HINTS)
    return True


def _passthrough(captured: str) -> bool:
    """若 `captured` 本身已是合法 JSON 对象，原样打到 stdout 并返回 True。

    判定放宽到「以 `{` 开头」即可 —— `json.loads` 自己容忍首尾空白。
     早先要求 `endswith("}")`，遇到带尾随换行的输出就判不过。
    """
    stripped = (captured or "").strip()
    if not stripped.startswith("{"):
        return False
    try:
        json.loads(stripped)
    except json.JSONDecodeError:
        return False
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
        if _passthrough(captured):
            raise
        if not captured and code == 0:
            payload = build_payload(command, ok=True, output="", exit_code=0)
        else:
            payload = build_payload(
                command, ok=(code == 0), output=captured, exit_code=code,
                exc=None if code == 0 else CommandExitError(code, captured),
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
