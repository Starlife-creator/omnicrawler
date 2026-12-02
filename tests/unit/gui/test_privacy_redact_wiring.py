"""`privacy/redact_enabled` 这个开关必须**真的控制日志脱敏**。

## 为什么

`gui/settings.py` 提供 `privacy_redact_enabled`，`docs/PRIVACY.md` §5 对用户承诺：

> 隐私脱敏开关（`privacy/redact_enabled`，默认开启）：控制日志与错误对话框中的
> URL / 凭据参数脱敏；关闭后日志可能记录带查询参数的完整 URL。

而实测：**全仓没有任何一处读它**（除了它自己的 getter/setter 和两条存取测试）。
开关不接线 = 对用户的承诺无效。

## 修法

`configure_logging()` 增加 `redact_query` 参数，GUI 启动时从 `AppSettings` 读取并传入；
`JsonFormatter` 与 `_RedactingFormatter` 各自接受该开关。

★ 默认值保持 `True` —— **安全侧的默认不能因为「接了个开关」而变**。

## 守卫

- 开关开（默认）：日志里查询参数值被遮；
- 开关关：查询参数值**保留**（这是用户显式要求的，`PRIVACY.md` 已告知风险）；
- **无论开关如何**，`user:pass@` 的口令必须遮 —— 那不是参数，是 URL 自身的凭据；
- `configure_logging` 的签名与默认值不得因为接开关而回退。
"""

from __future__ import annotations

import inspect
import logging

from omnicrawler.core.logging_utils import JsonFormatter, _text_formatter, configure_logging

_SECRET = "sk-SWITCH-4242"


def _record(message: str) -> logging.LogRecord:
    return logging.LogRecord(
        name="omnicrawler.test", level=logging.WARNING, pathname=__file__,
        lineno=1, msg=message, args=(), exc_info=None,
    )


def test_configure_logging_accepts_the_switch() -> None:
    """★ 装配守卫：`configure_logging` 必须有 `redact_query` 形参。

    没有它就意味着 GUI 的隐私开关又变回一个装饰。
    """
    params = inspect.signature(configure_logging).parameters
    assert "redact_query" in params, f"configure_logging 缺 redact_query：{sorted(params)}"
    assert params["redact_query"].default is True, "默认必须是开（安全侧）"


def test_formatters_accept_the_switch() -> None:
    """两个 formatter 都得能接受开关 —— 只接一个就是「控制台干净、落盘泄漏」。"""
    assert "redact_query" in inspect.signature(JsonFormatter).parameters
    assert "redact_query" in inspect.signature(_text_formatter).parameters


def test_switch_on_redacts_query_values() -> None:
    """开（默认）时查询参数值被遮。"""
    out = _text_formatter(redact_query=True).format(_record(f"?api_key={_SECRET}"))
    assert _SECRET not in out, out


def test_switch_off_keeps_query_values() -> None:
    """★ 反向对照：关闭时保留 —— 否则这个开关又是个摆设。"""
    out = _text_formatter(redact_query=False).format(_record(f"?api_key={_SECRET}"))
    assert _SECRET in out, "开关关了却仍在脱敏 —— 它没有生效"


def test_url_credentials_redacted_regardless_of_switch() -> None:
    """★ 开关不管怎么设，`user:pass@` 的口令都必须遮。

    那不是「查询参数」，是 URL 自身的凭据—— 开关只说「查询参数要不要脱」。
    """
    for enabled in (True, False):
        out = _text_formatter(redact_query=enabled).format(_record("https://alice:pw99@h/x"))
        assert "pw99" not in out, f"redact_query={enabled} 时口令泄漏：{out}"


def test_json_formatter_honours_the_switch() -> None:
    on = JsonFormatter(redact_query=True).format(_record(f"?token={_SECRET}"))
    off = JsonFormatter(redact_query=False).format(_record(f"?token={_SECRET}"))
    assert _SECRET not in on
    assert _SECRET in off
