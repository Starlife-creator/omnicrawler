"""Post-terminal, optional Markdown handoff. Primary run state is independent."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..core.file_lock import file_lock
from ..extraction.page_markdown import PageMarkdownError
from ..quality.delivery_privacy import delivery_privacy
from ..state import StateStore
from .page_markdown_delivery import export_page_markdown


def _error(exc: Exception) -> str:
    if isinstance(exc, FileExistsError):
        return "目标已经存在；请用新的 .md 文件名重试，不会覆盖。"
    if isinstance(exc, PageMarkdownError):
        return str(exc)
    if isinstance(exc, PermissionError):
        return "无法读取归档或写入目标；请检查该工作区与输出目录的权限。"
    return "未完成正文交付；请检查本地归档、交付脱敏配置和新文件的目标目录。"


def _pending(state: StateStore, run_id: str, config: AppConfig) -> str | None:
    rows = state.rows(
        "SELECT status,config_path,json_extract(summary_json,'$.page_markdown.status') AS delivery, "
        "json_extract(summary_json,'$.page_markdown.privacy_fingerprint') AS privacy FROM runs WHERE run_id=?",
        (run_id,),
    )
    if (not rows or rows[0]["status"] not in {"succeeded", "partial_success"}
            or rows[0]["delivery"] not in {"pending", "failed"}):
        raise ValueError("仅可重试本次运行待完成或失败的自动交付；另存请使用不带 --retry-auto 的命令")
    if Path(rows[0]["config_path"]).resolve() != config.path.resolve():
        raise ValueError("自动交付重试需要原运行的任务配置；不能用同工作区的其他任务更新其回执。")
    previous = rows[0]["privacy"]
    return previous if isinstance(previous, str) else None


def _attempt(config: AppConfig, state: StateStore, run_id: str, target: Path | None) -> dict[str, Any]:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", run_id):
        raise ValueError("运行 ID 无效")
    work = config.workspace.resolve()
    _pending(state, run_id, config)  # Do not create a lock for an unrelated or completed run.
    gate = work / f".page-markdown-{run_id}.lock"
    if gate.is_symlink() or gate.resolve() != gate:
        raise ValueError("正文交付锁不在工作区")
    with file_lock(gate, busy_message="该运行正在交付正文，请稍后重试"):
        pinned = _pending(state, run_id, config)  # Recheck after acquiring ownership.
        try:
            policy = delivery_privacy(config, sharing=True)
            current = policy.fingerprint()
            if pinned is not None and pinned != current:
                raise PageMarkdownError("该运行分享脱敏规则已改变；请恢复原策略再重试，或使用普通命令另存。")
            pinned = current
            if target is None:
                output = work / "output"
                if output.resolve() != output or not output.is_dir():
                    raise PageMarkdownError("自动交付需要工作区内的普通 output 目录。")
                target = output / f"pages-{run_id}.md"
            receipt = {"status": "succeeded", **export_page_markdown(config, target, run_id, privacy=policy)}
        except Exception as exc:  # An optional artifact cannot undo committed primary records.
            receipt = {"status": "failed", "error_type": type(exc).__name__, "error": _error(exc)}
        if pinned is not None:
            receipt["privacy_fingerprint"] = pinned
        try:
            state.save_page_markdown_receipt(run_id, receipt)
        except Exception as exc:
            # The file might already exist; never pretend a persistence failure erased it.
            return {**receipt, "receipt_saved": False, "receipt_error_type": type(exc).__name__}
        return receipt


def try_automatic_delivery(config: AppConfig, state: StateStore, run_id: str) -> dict[str, Any]:
    try:
        return _attempt(config, state, run_id, None)
    except Exception as exc:
        # E.g. ownership conflict or unavailable database: the stored receipt remains pending.
        return {"status": "unconfirmed", "receipt_saved": False, "error_type": type(exc).__name__,
                "error": "无法确认自动交付，请查看该次运行回执并在需要时离线重试。"}


def retry_auto_delivery(config: AppConfig, run_id: str, target: Path) -> dict[str, Any]:
    database = config.workspace / "state.sqlite3"
    if not database.is_file():
        raise ValueError("工作区没有已结束的运行")
    with StateStore(database) as state:
        return _attempt(config, state, run_id, target)
