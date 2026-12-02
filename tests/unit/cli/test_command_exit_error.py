"""十三、「命令以 1 退出」不是一个可用的 error 三件套。

## 为什么要有这个文件

`AGENTS.md` 对 agent 面的承诺是：失败时 envelope 带
`error` 三件套（`message` / `suggestion` / `is_retryable`），
agent 据此决定「原样重试 / 改输入 / 放弃」。

但「命令自己以非零码退出、没抛异常」这种情形，旧实现合成了一个**裸**
`RuntimeError`：

```json
{"type": "RuntimeError", "message": "命令以 1 退出",
 "suggestion": "运行 omnicrawler doctor 诊断环境，或用 --log-level DEBUG 复现",
 "is_retryable": true}
```

于是一次**安全策略拦截**（私有地址 / 超出种子站点）对 agent 说的是：

- `is_retryable: true` ⇒ 「原样重试可能成功」—— **重试永远一样**；
- `suggestion` 叫他跑 `doctor` —— 而 doctor 对「这个地址不在范围内」
  帮不上忙。

真正的结论其实**就在 `output` 里**写着（「被安全策略或 robots 拦住」+
「security-report」）—— 只是没有被提到 `error` 里去。

## 修法

新增 `CommandExitError(code, output)`，把命令自己的 `output` 一并带上：

- `_suggest` 从 `output` 里认出具体原因（安全策略 / 凭据），
  认不出才落到「看 output 里的判断两行」；
- `_is_retryable` 对它**默认不可重试**，只有 `output` 里出现网络/超时/限流
  类线索时才说 True。

★ 核心判据：**不知道能不能重试时，不应该默认说能。**
“默认可重试”在一个面向 agent 的接口上是**往错的方向猜**：
它会让 agent 在必然失败的路上浪费重试预算。

## 守卫

- 安全策略拦截的 output ⇒ `is_retryable` **False**，且 `suggestion` 不得只是 doctor；
- 超时类 output ⇒ 仍然 True（不能一刀切成 False）；
- 普通 `RuntimeError` 的旧行为不变（防止把分支写宽）。
"""

from __future__ import annotations

from omnicrawler.cli._json_envelope import CommandExitError, _is_retryable, _suggest

#: 一次真实运行被安全策略拦截时的 output（截取自 2026-12-03 实测）。
_BLOCKED_OUTPUT = (
    "\n⚠ 本次任务有效记录为 0。"
    "\n   判断：有 1 个地址被安全策略或 robots 拦住，页面从未被抓取。"
    "\n   下一步：omnicrawler security-report 查看拦截明细；"
)


def test_policy_block_is_not_retryable() -> None:
    """★ 核心：被安全策略拦截不是「原样重试就能好」的事。"""
    exc = CommandExitError(1, _BLOCKED_OUTPUT)
    assert _is_retryable(exc) is False, (
        "安全策略拦截被标成了可重试 —— agent 会徒劳地原样重试"
    )


def test_policy_block_suggestion_points_at_the_real_next_step() -> None:
    """建议必须指向 security-report，而不是只叫人跑 doctor。"""
    exc = CommandExitError(1, _BLOCKED_OUTPUT)
    suggestion = _suggest(exc)
    assert "doctor" not in suggestion or "security-report" in suggestion, suggestion
    assert "范围" in suggestion or "security-report" in suggestion, suggestion


def test_timeout_output_stays_retryable() -> None:
    """反向对照：真的可重试的不能被一刀切成 False。"""
    exc = CommandExitError(1, "❌ 任务失败：请求超时（timeout=30s）")
    assert _is_retryable(exc) is True


def test_unknown_exit_code_output_is_not_retryable() -> None:
    """认不出原因时不得默认说能重试。"""
    exc = CommandExitError(1, "某些我们没预料到的输出")
    assert _is_retryable(exc) is False
    assert "output" in _suggest(exc)


def test_plain_runtime_error_behaviour_is_unchanged() -> None:
    """防止把分支写宽：普通 RuntimeError 仍按旧规则。"""
    plain = RuntimeError("unexpected internal state")
    assert _is_retryable(plain) is True
    assert "doctor" in _suggest(plain)


def test_command_exit_error_carries_the_output() -> None:
    """output 必须真的带上了 —— 否则上面那些判断全都无从发生。"""
    exc = CommandExitError(3, "具体输出")
    assert exc.exit_code == 3
    assert exc.output == "具体输出"
