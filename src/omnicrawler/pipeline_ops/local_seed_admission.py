"""Preserve the whole declared native-file selection across interrupted admission."""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.config import AppConfig
    from ..state import StateStore

STAGE = "local_seed_admission"
KEY = "selection-v1"

INCOMPLETE_ADMISSION = (
    "上一次本地文件批次尚未完整入队，不能从现有队列续跑或重试。"
    "请保留原有交付，核对完整原选中文件后按原配置重新运行；"
    "如原始选择无法核对，请使用新的工作区。"
)


def require_complete_local_admission(
    state: StateStore, *, restart: tuple[AppConfig, str] | None = None,
) -> None:
    latest = state.latest_local_seed_admission()
    if latest is None or latest[0] == "succeeded":
        return
    # The queue is shared within the workspace. A matching selection excludes
    # an incomplete restart but does not identify the task entitled to resolve it.
    if restart is not None:
        config, digest = restart
        task_id = str(config.section("project").get("task_id", ""))
        expected = "id:" + task_id if task_id else "legacy:" + config.project_name
        same_task = latest[2] == expected and (bool(task_id) or str(config.path) == latest[3])
        if same_task and digest == latest[1]:
            return
    raise ValueError(INCOMPLETE_ADMISSION)
