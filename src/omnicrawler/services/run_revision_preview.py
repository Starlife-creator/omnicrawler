"""Read-only goal revision proposals bound to a paused run; never apply a plan."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from ..core.config import AppConfig
from ..pipeline_ops.plan_compiler import compile_task_plan, diff_plans, redact_plan_output
from ..pipeline_ops.task_ir import TaskIR
from ..runtime.run_control import RunControl
from ..templates.capture import config_digest


def _classify(path: str) -> str:
    dotted = path + "."
    if dotted.startswith(("source.seeds.", "source.seeds[", "crawl.allow_domains.", "crawl.allow_domains[",
                          "egress.", "http.headers.", "http.allow_private_network.", "session.", "auth.",
                          "plugins.", "processors.", "ai.")):
        return "access_review"
    if dotted.startswith(("extract.", "quality.", "updates.identity_fields.", "updates.identity_fields[")):
        return "local_recompute_candidate"
    if dotted.startswith(("crawl.", "resources.", "tuning.")):
        return "remaining_budget_review"
    if dotted.startswith(("outputs.", "storage.", "updates.notifications.")):
        return "delivery_review"
    return "manual_review"


def preview_run_revision(base: AppConfig, proposed: AppConfig, run_id: str) -> dict[str, Any]:
    """Verify the recorded parent, current control generation, and a read-only queue snapshot."""
    if base.workspace != proposed.workspace or base.root != proposed.root:
        raise ValueError("改目标不能切换到另一个项目或工作区")
    if base.section("project").get("task_id") != proposed.section("project").get("task_id"):
        raise ValueError("改目标必须绑定同一任务")
    if base.trial or proposed.trial:
        raise ValueError("试跑不接受运行目标修订")
    control = RunControl(base.workspace)
    state = control.read()
    generation = state.get("generation")
    if state.get("paused") is not True or state.get("stop_requested") is True or not isinstance(generation, str):
        raise ValueError("运行未处于可预览的暂停世代")
    database = base.workspace.resolve() / "state.sqlite3"
    if database.resolve() != database:
        raise ValueError("状态库不是当前工作区的原件")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=1.0)) as con:
        con.execute("BEGIN")
        row = con.execute(
            "SELECT r.config_path,r.status,c.payload_json FROM runs r JOIN stage_checkpoints c USING(run_id) "
            "WHERE r.run_id=? AND c.stage='setup' AND c.idempotency_key='setup' AND c.status='succeeded'",
            (run_id,),
        ).fetchone()
        if row is None or Path(row[0]).resolve() != base.path.resolve() or row[1] not in {"running", "paused"}:
            raise ValueError("无法确认当前活动运行及其原任务")
        setup = json.loads(row[2])
        if not isinstance(setup, dict) or setup.get("config_sha256") != config_digest(base):
            raise ValueError("原任务与运行启动时的配置不一致")
        if setup.get("control_generation") != generation:
            raise ValueError("预览运行不属于当前控制世代")
        inflight = con.execute("SELECT 1 FROM frontier WHERE status='in_progress' LIMIT 1").fetchone() is not None
        before = compile_task_plan(TaskIR.from_config(base.raw))
        after = compile_task_plan(TaskIR.from_config(proposed.raw))
        changes = []
        for item in diff_plans(before, after):
            if item["path"].startswith("config."):
                path = item["path"].removeprefix("config.")
                changes.append({**item, "path": path, "treatment": _classify(path)})
        if control.read() != state:
            raise ValueError("运行控制已变化，请重新获取预览")
        return redact_plan_output({
            "status": "revision_preview",
            "run_id": run_id,
            "control_generation": generation,
            "before_plan_sha256": before.plan_hash,
            "after_plan_sha256": after.plan_hash,
            "configuration_changed": config_digest(base) != config_digest(proposed),
            "changes": changes,
            "plan_conflicts": list(after.conflicts),
            "inflight_observed": inflight,
            "remaining_budget_verified": False,
            "reuse_verified": False,
            "safe_point_verified": False,
            "new_access_approved": False,
            "applied": False,
        })
