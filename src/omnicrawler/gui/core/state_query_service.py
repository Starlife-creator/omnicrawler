"""C-#13：GUI 状态库查询薄适配层（同步 / 异步迁移共用骨架）。

背景：``views/developer_inspector.py``、``views/project_dialogs.py``、
``views/reprocess_review.py`` 此前在 UI 线程直接 ``with StateStore(db) as state:``
执行查询。本模块把**不接触 Qt 控件**的查询语义收拢为纯函数，供两条路径复用：

* 当前同步调用点（迁移完成前的过渡形态）；
* 未来的 ``BackgroundWorker`` / ``SqliteQueryWorker`` 后台线程；工作线程内只允许
  调用本模块函数读取数据，结果经信号回投 UI 线程后再触碰控件（线程规则见
  ``docs/GUI_STATE_LOADING.md``）。

**当前状态：骨架就位、尚未接线。** 三个直连点位的负载测量结论与迁移触发条件
记录在架构文档；状态库规模或查询复杂度上升后，先按文档重测，再把调用点切换到
后台 worker 调用本模块。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..i18n import _


def load_recent_runs(db_path: Path, limit: int = 50) -> list[dict[str, Any]]:
    """读取最近运行记录；数据库不存在或查询异常时返回空列表（只读检视口径）。"""
    from ...state import StateStore

    if not db_path.is_file():
        return []
    try:
        with StateStore(db_path) as state:
            return list(state.list_runs(limit))
    except Exception:  # noqa: BLE001 - 只读检视，DB 异常不阻塞界面
        return []


def load_timeline(
    db_path: Path, run_id: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """读取单次运行的记录、状态事件与阶段 checkpoint 时间线。

    Returns:
        ``(run, events, stages)``；未匹配到运行时 ``run`` 为 None。

    ``db_path`` 不存在时直接返回空三元组，**不打开 Store**：
    ``StateStore.__init__`` 会建库建表，于是「看一眼详情页」这件事会凭空
    在磁盘上造出一个状态库 —— 对纯只读的检视入口，这是不该有的副作用。
    """
    from ...state import StateStore

    if not db_path.is_file():
        return None, [], []
    with StateStore(db_path) as state:
        run = next((r for r in state.list_runs(500) if r["run_id"] == run_id), None)
        events = state.run_events(run_id)
        stages = state.run_stages(run_id)
        return run, list(events), list(stages)


def load_run_selector_rows(db_path: Path, limit: int = 30) -> list[dict[str, Any]]:
    """读取运行对比选择器所需的 ``run_id / started_at / status`` 行。"""
    from ...state import StateStore

    if not db_path.is_file():
        return []
    with StateStore(db_path) as state:
        return list(
            state.rows(
                "SELECT run_id, started_at, status FROM runs "
                "ORDER BY started_at DESC LIMIT ?",
                (limit,),
            )
        )


def resolve_review_item(db_path: Path, record_id: str, decision: str, *, actor: str = "local-user", reason: str = "manual review queue resolution") -> dict[str, Any]:
    """GUI adapter for the audited, non-destructive review queue resolution write."""
    from ...state import StateStore
    with StateStore(db_path) as state:
        return state.resolve_review(record_id, decision, actor=actor, reason=reason)


def commit_review_intent(db_path: Path, *, source: Path, project: str,
                         headers: list[str], rows: list[dict[str, str]], version: str,
                         record_id: str, field: str, original: str, kind: str,
                         value: str, scope_field: str, scope_value: str,
                         reason: str, actor: str = "gui-intent-editor") -> dict[str, Any]:
    """Persist one GUI intent and materialize a new CSV; never touches the frozen source."""
    from ...review.edit_intents import EditIntentLedger
    from ...state import StateStore

    row = next((item for item in rows if item.get("record_id") == record_id), None)
    if row is None:
        raise ValueError(_("当前正式交付中已没有所选记录"))
    if str(row.get(field, "")) != original:
        raise ValueError(_("所选值已变化，旧建议不能覆盖新稿"))
    targets = (record_id,) if kind == "cell" else tuple(
        str(item["record_id"]) for item in rows if str(item.get(scope_field, "")) == scope_value)
    if kind in {"batch", "rule"} and record_id not in targets:
        raise ValueError(_("范围值与所选记录不匹配"))
    if not db_path.is_file():
        raise ValueError(_("缺少本工作区状态库"))
    snapshot = {"headers": headers, "rows": rows}
    with StateStore(db_path) as state:
        ledger = EditIntentLedger(state)
        ledger.activate(project, version, snapshot=snapshot, actor=actor)
        op_id = f"gui:{kind}:{version}:{record_id}:{field}:{len(ledger.events(project))}"
        rule = {"scope": scope_value, "where": {scope_field: scope_value}} if kind in {"candidate", "rule"} else None
        ledger.propose(op_id=op_id, kind=kind, project=project, base_version=version,
                       actor=actor, reason=reason, field=field, targets=targets,
                       value=value, rule=rule)
        target = source.with_name(f"effective-{kind}.csv")
        result = ledger.write_effective_csv(project=project, source=str(source),
                                            target=str(target), scope_field=scope_field)
    return result


def _xml_snapshot_from(ledger: Any, old_path: Path, new_path: Path) -> dict[str, Any]:
    from ...review.xml_versions import XmlReviewWorkbench, read_xml_version

    workbench = XmlReviewWorkbench(ledger, read_xml_version(old_path), read_xml_version(new_path), activate=False)
    events = [item for item in ledger.events(workbench.project)
              if item["kind"] not in {"activate", "revoke"}]
    revoked = {item["target_op"] for item in ledger.events(workbench.project) if item["kind"] == "revoke"}
    return {"project": workbench.project, "old_version": workbench.old.version,
            "new_version": workbench.new.version, "old_digest": workbench.old.digest,
            "new_digest": workbench.new.digest,
            "changed": [dict(item) for item in workbench.diff["changed"]],
            "withdrawn": list(workbench.diff["withdrawn"]),
            "cells": [{"record_id": cell.record_id, "field": cell.field, "value": cell.value,
                       "state": cell.state, "changed": cell.changed, "withdrawn": cell.withdrawn}
                      for cell in workbench.cells()],
            "revisable": [{"event_id": item["event_id"], "kind": item["kind"],
                           "field": item["field"], "targets": list(item["targets"]),
                           "value": item["value"]}
                          for item in events if item["event_id"] not in revoked]}


def xml_review_snapshot(db_path: Path, old_path: Path, new_path: Path) -> dict[str, Any]:
    """Read-only GUI adapter for the dual-version XML review state."""
    from ...state import StateStore
    if not db_path.is_file():
        raise ValueError(_("缺少工作区状态库，请先运行任务"))
    with StateStore(db_path) as state:
        from ...review.edit_intents import EditIntentLedger
        return _xml_snapshot_from(EditIntentLedger(state), old_path, new_path)


def commit_xml_review_intent(db_path: Path, old_path: Path, new_path: Path, *,
                             action: str = "propose", event_id: str = "", target_op: str = "",
                             kind: str = "cell", record_id: str = "", field: str = "",
                             value: str = "", targets: tuple[str, ...] = (),
                             actor: str = "xml-review-gui", reason: str = "") -> dict[str, Any]:
    """Persist one explicit XML review intent/revoke and return the replayed snapshot."""
    from ...review.edit_intents import EditIntentLedger
    from ...review.xml_versions import XmlReviewWorkbench, read_xml_version
    from ...state import StateStore
    if not db_path.is_file():
        raise ValueError(_("缺少工作区状态库，请先运行任务"))
    with StateStore(db_path) as state:
        ledger = EditIntentLedger(state)
        workbench = XmlReviewWorkbench(ledger, read_xml_version(old_path), read_xml_version(new_path))
        if action == "revoke":
            workbench.revoke(event_id=event_id, target_op=target_op, actor=actor, reason=reason)
        elif action == "propose":
            if not event_id:
                event_id = f"xml:{kind}:{len(ledger.events(workbench.project))}"
            workbench.propose(op_id=event_id, kind=kind, record_id=record_id, field=field,
                              value=value, actor=actor, reason=reason, targets=targets)
        else:
            raise ValueError("unknown XML review action")
        return _xml_snapshot_from(ledger, old_path, new_path)


def export_xml_review(db_path: Path, old_path: Path, new_path: Path, target: Path) -> dict[str, Any]:
    """Materialize reviewed XML through the GUI state adapter; source XML is immutable."""
    from ...review.edit_intents import EditIntentLedger
    from ...review.xml_versions import XmlReviewWorkbench, read_xml_version
    from ...state import StateStore
    if not db_path.is_file():
        raise ValueError(_("缺少工作区状态库，请先运行任务"))
    with StateStore(db_path) as state:
        ledger = EditIntentLedger(state)
        workbench = XmlReviewWorkbench(ledger, read_xml_version(old_path), read_xml_version(new_path), activate=False)
        return workbench.write_effective_xml(target)
