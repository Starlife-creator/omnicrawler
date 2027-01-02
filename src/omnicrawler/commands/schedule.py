"""定时任务调度命令。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.config import load_config, require_config_path
from ..runtime.scheduler import ScheduleStore

# ★ 2026-11-27：`Pipeline` 只在 `run-due` 用到，改为**用到时**才导入。
#
#   实测 `import omnicrawler.pipeline` 约 418 ms（连带 bs4 / html_tools /
#   extraction.extractors）。本模块被 `cli._handlers` 顶层导入 ⇒ 这一处 eager
#   import 会传染给**每一条 CLI 命令**，包括 `schedule list` 这种纯查询。


def _json(value: Any) -> str:
    import json
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def execute(
    action: str, *,
    database: str = "",
    name: str = "", config_path: str = "",
    every_seconds: int = 0,
    require_ac: bool = False, require_network: bool = False,
    minimum_battery: int | None = None,
    limit: int = 1,
) -> dict[str, Any]:
    db_path = Path(database).expanduser().resolve()
    with ScheduleStore(db_path) as schedules:
        if action == "add":
            schedule_id = schedules.add(
                name, Path(config_path), every_seconds,
                conditions={
                    "require_ac": require_ac,
                    "require_network": require_network,
                    "minimum_battery_percent": minimum_battery,
                },
            )
            return {"schedule_id": schedule_id}
        if action == "list":
            return {"schedules": schedules.list()}
        if action == "run-due":
            def runner(path: Path) -> dict[str, Any]:
                # B09-003：run-due 的 config_path 来自本地调度库，消费前强制校验
                # 存在且位于 CWD 内（与 queue 本地降级模式对齐，防越界加载）。
                from ..pipeline import Pipeline  # 惰性：见文件头说明
                from ..services.agenda_preview import preview_agenda

                config_path = require_config_path(path, require_inside_cwd=True)
                task_config = load_config(config_path)
                with Pipeline(task_config) as pipeline:
                    result = pipeline.run()
                    recent = [row["run_id"] for row in pipeline.state.rows(
                        "SELECT run_id FROM runs ORDER BY rowid DESC LIMIT 8")]
                if (isinstance(result, dict) and len(recent) >= 2 and result.get("run_id") == recent[0]
                        and "agenda_watch" in task_config.section("task")):
                    try:
                        preview = preview_agenda(task_config, recent[-1], result["run_id"])
                    except (ValueError, OSError, KeyError, TypeError, AttributeError, LookupError, OverflowError):
                        preview = {}
                    intents = preview.get("intents") if isinstance(preview, dict) else None
                    if (isinstance(preview, dict) and preview.get("status") == "agenda_preview"
                            and isinstance(intents, list) and intents):
                        result = {**result, "schedule_intent": {
                            "intents": [{"id": item.get("id"), "state": item.get("state"),
                                         "next_check_at": item.get("next_check_at")} for item in intents],
                            "deadline_at": preview.get("latest_at"),
                        }}
                return result
            return {"results": schedules.run_due(runner, limit=limit)}
    raise ValueError(f"未知调度操作: {action}")
