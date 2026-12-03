r"""`PRIVACY.md` 对隐私开关的描述必须与代码一致。

## 为什么

`docs/PRIVACY.md` §5 曾写：

    隐私脱敏开关控制「日志与错误对话框」中的 URL / 凭据参数脱敏

实测：该开关在全仓**只有一个消费者**：

    gui/main.py  configure_logging(redact_query=privacy_redact_enabled)

错误对话框（`gui/delegates/error_dialog.py::redact_error`）根本不读它，
始终脱敏。两者本来就不应共一个开关。

## 修法

**修文档，不修代码**。理由：错误对话框那份文本的用途就是「拷贝发给别人」，
不应存在一个能被关掉的切换。把它接上开关反而是一次安全退化。

## 守卫

- `PRIVACY.md` 不得声称该开关控制错误对话框；
- **反向对照**：文档必须仍然说明它控制日志。
"""

from __future__ import annotations

from pathlib import Path

_DOC = Path(__file__).resolve().parents[3] / "docs" / "PRIVACY.md"


def _text() -> str:
    return _DOC.read_text(encoding="utf-8")


def test_switch_is_documented_as_log_only() -> None:
    """★ 开关只管日志 —— 文档必须与代码一致。"""
    text = _text()
    assert "privacy/redact_enabled" in text, "文档里找不到这个开关"
    # 反向：不得再把它描述成同时管错误对话框
    assert "日志与错误对话框中的" not in text, (
        "PRIVACY.md 仍在声称该开关控制错误对话框，但代码里它没有这个消费者"
    )


def test_error_dialog_redaction_is_unconditional() -> None:
    """★ 反向对照：错误对话框的脱敏不得受开关控制。"""
    import inspect

    from omnicrawler.gui.delegates.error_dialog import ErrorDialogHelper

    source = inspect.getsource(ErrorDialogHelper.redact_error)
    assert "privacy_redact_enabled" not in source, "redact_error 不该读这个开关"
    assert "redact_query" not in source, "redact_error 不该受 redact_query 控制"
