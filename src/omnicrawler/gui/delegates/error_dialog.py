"""Error dialog display with privacy redaction."""
from __future__ import annotations

import re
import traceback
from types import TracebackType
from typing import Any

from PySide6.QtWidgets import QApplication, QMessageBox

from ..i18n import _
from ._base import _BaseDelegate


class ErrorDialogHelper(_BaseDelegate):
    """Error dialog display with privacy redaction."""

    def show_error_dialog(
        self, exc: BaseException, context: str = "", *, retry_callback: Any = None,
        traceback_obj: TracebackType | None = None
    ) -> None:
        """Show an error dialog with privacy redaction."""
        mw = self._mw
        tb = "".join(traceback.format_exception(
            type(exc), exc, traceback_obj if traceback_obj is not None else exc.__traceback__
        ))
        if context:
            tb = context + "\n\n" + tb
        redacted_tb = self.redact_error(tb)
        msg = QMessageBox(mw)
        msg.setWindowTitle(_("发生错误"))
        msg.setText(_("应用程序遇到一个错误: {0}").format(self.redact_error(str(exc))[:200]))
        msg.setDetailedText(redacted_tb)
        if retry_callback is not None:
            retry_btn = msg.addButton(_("重试"), QMessageBox.ButtonRole.ActionRole)
            assert retry_btn is not None
            retry_btn.clicked.connect(lambda: (msg.close(), retry_callback()))
        help_btn = msg.addButton(_("查看帮助"), QMessageBox.ButtonRole.HelpRole)
        assert help_btn is not None
        copy_btn = msg.addButton(_("复制错误详情"), QMessageBox.ButtonRole.ActionRole)
        assert copy_btn is not None
        msg.addButton(_("关闭"), QMessageBox.ButtonRole.RejectRole)
        _clipboard = QApplication.clipboard()
        assert _clipboard is not None
        help_btn.clicked.connect(lambda: (msg.close(), mw._help_center.show_help("troubleshooting")))
        # C-#4：报告注释头不是待翻译界面文案，不应包进 _() 污染 .pot 消息表。
        copy_btn.clicked.connect(lambda: _clipboard.setText(
            "# OmniCrawler GUI 错误报告\n# 配置中的网址和选择器已被隐藏以保护隐私\n# \n" + redacted_tb  # noqa
        ))
        msg.exec()

    def redact_error(self, text: str) -> str:
        """脱敏错误文本（这份文本会被用户复制发给别人）。

        ★★ 2026-12-03（实测）：凭据正则原来要求参数名**完全等于**
        那几个词（`[?&](?:key|token|...)[=:]`），于是真实世界最常见的几种形态**全部漏掉**：

            ?api_key=sk-...        → 未遮
            ?access_token=sk-...   → 未遮
            ?client_secret=sk-...  → 未遮
            ?x-api-key=sk-...      → 未遮
            ?token=...             → 遮了（只有完全命中的才遮）

        ★ 而这份文本**正是用户会复制去发给他人的**（「复制错误详情」按钮）——
        漏掉的就是真往外发的。

        修法只动**参数名的匹配方式**（改成子串匹配）。

        ★ 主机仍然整体遮掉 —— 不把既有的严格度放宽。
        这里与日志路径（保留主机、`<redacted>` 标记）故意保持不同：
        错误报告是要发给**他人**的，主机也不应带出去。
        """
        text = re.sub(
            r'https?://[^\s\'"<>]+',
            lambda m: re.sub(r'(https?://)[^/\s\'"<>]+', r'\1[REDACTED]', m.group(0)),
            text,
        )
        # ★★ 2026-12-03：**无 scheme 的 `user:pass@host` 也要遮**。
        #
        #   上面那个正则只认 `https?://` 开头。而真实的异常文本里，
        #   凭据很常以**灵散形式**出现：
        #
        #       InvalidURL: nonnumeric port: 'alice:tok_live_9@api.example.com'
        #       连接失败: alice:tok_live_9@api.example.com 无法解析
        #
        #   实测：两条都**原样输出**。而这份文本正是用户会复制去发给他人的。
        #
        #   ★ 同一形态在 `security/policy.py` 已经修过一次 —— 这里是第三处。
        #   前瞻不能匹配 `//`、`/`、已有文本里的 `@`（防止越界吞掉前面的词）。
        text = re.sub(
            r"(?<![\w/:])[^\s\'\"<>@/]+@(?=[\w.-]+)",
            "[REDACTED]@",
            text,
        )
        # S3.1.14：只替换凭据上下文（普通句子里的问号不动）。
        # ★ 2026-12-03：参数名用**子串**匹配 —— `api_key` / `access_token` / `client_secret`
        #   / `x-api-key` 这些都得命中，而不只是完全等于 `key` / `token` / `secret`。
        text = re.sub(
            r"(?i)([?&][^=&\s'\"<>]*(?:key|token|secret|passwd|password|signature|sig|hmac|bearer|jwt"
            r"|credential|auth|session|cookie)[^=&\s'\"<>]*[=:])([^&\s'\"<>]*)"
            r"",
            lambda m: m.group(1) + "[REDACTED]",
            text,
        )
        text = re.sub(r'(selector[=:]\s*["\'])([^"\']+)(["\'])', r'\1[REDACTED]\3', text)
        return text
