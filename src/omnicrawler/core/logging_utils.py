from __future__ import annotations

import io
import json
import logging
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from ..security.redaction import redact_log_text, redact_url

_KNOWN_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


class JsonFormatter(logging.Formatter):
    def __init__(self, *, redact_query: bool = True) -> None:
        super().__init__()
        self._redact_query = redact_query

    def _redact(self, value: str) -> str:
        return redact_log_text(value) if self._redact_query else redact_url(value)

    def format(self, record: logging.LogRecord) -> str:
        value = {
            "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": self._redact(record.getMessage()),
        }
        for key in ("run_id", "request_id", "task_id", "stage", "url", "site"):
            if hasattr(record, key):
                # P9-A1（B05-024）：url/site 可能内嵌凭据（scheme://u:p@h），写 JSON 前脱敏
                #
                # ★ 2026-12-03：改用 `_redact()`。此前这里写死 `redact_url()`，
                #   于是 `?api_key=` / `?token=` 这一类**查询参数凭据原样写进日志**；
                #   而同一条记录的 `message` 字段走的是 `_redact()`（会遮查询参数）。
                #   同一份 JSON 里两个字段脱敏强度不一样，那是难查的漏洞。
                value[key] = self._redact(str(getattr(record, key)))
        if record.exc_info:
            value["exception"] = self.formatException(record.exc_info)
        return json.dumps(value, ensure_ascii=False, default=str)


class _RedactingFormatter(logging.Formatter):
    def __init__(self, fmt: str, *, redact_query: bool = True) -> None:
        super().__init__(fmt)
        self._redact_query = redact_query

    """文本 formatter：对最终消息做脱敏（URL 凭据 + 敏感查询参数）。

    FINAL-S10：原实现只有 JsonFormatter 脱敏，文件日志（text formatter）
    明文落盘带凭据 URL——同一事件控制台干净、omnicrawler.log 泄漏。
    注意：父类 format() 会无条件用 getMessage() 覆写 record.message，
    因此必须把脱敏结果写入 record.msg 并清空 args，而非预写 message。
    """

    def format(self, record: logging.LogRecord) -> str:
        record.msg = (redact_log_text if self._redact_query else redact_url)(record.getMessage())
        record.args = None
        return super().format(record)


def _text_formatter(*, redact_query: bool = True) -> logging.Formatter:
    return _RedactingFormatter(
        "%(asctime)s %(levelname)s %(name)s %(message)s", redact_query=redact_query
    )


def _log_file_path() -> Path:
    from ..core.runtime_paths import portable_data_root
    return portable_data_root() / "logs" / "omnicrawler.log"


def _stderr_stream() -> io.TextIOWrapper | io.StringIO:
    return getattr(sys, "__stderr__", None) or io.StringIO()


def configure_logging(
    level: str, log_format: str = "text", *, file_logging: bool = True, redact_query: bool = True
) -> None:
    # S1.1.2 后项（源B P2#64）：未知日志级别不再 AttributeError，fallback INFO。
    effective = _KNOWN_LEVELS.get(level.upper())
    if effective is None:
        effective = logging.INFO

    stderr_handler = logging.StreamHandler(_stderr_stream())
    stderr_handler.setFormatter(
        JsonFormatter(redact_query=redact_query)
        if log_format == "json"
        else _text_formatter(redact_query=redact_query)
    )

    root = logging.getLogger()
    # ★ 先 `close()` 再移除。`handlers.clear()` **只丢引用、不关文件**：
    # `RotatingFileHandler` 在构造时就打开了文件，于是每次重新配置日志都泄漏一个
    # 句柄（实测 2026-11-24：连续 configure 三次后，前两次的 stream 仍 `closed=False`）。
    # 桌面端每切一次日志级别 / 改一次配置就会调到这里；Windows 上被占用的日志文件
    # 还会挡住轮转与删除。
    for _handler in list(root.handlers):
        root.removeHandler(_handler)
        try:
            _handler.close()
        except Exception:  # noqa: BLE001 - 关闭一个 handler 失败不该阻断重新配置
            pass
    root.addHandler(stderr_handler)
    root.setLevel(effective)

    if file_logging:
        try:
            log_path = _log_file_path()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
            file_handler.setFormatter(_text_formatter(redact_query=redact_query))
            root.addHandler(file_handler)
        except OSError as exc:
            logging.getLogger(__name__).warning("无法创建文件日志: %s", exc)

    if effective is not _KNOWN_LEVELS.get(level.upper()):
        logging.getLogger(__name__).warning("未知日志级别 %r，回退到 INFO", level)
