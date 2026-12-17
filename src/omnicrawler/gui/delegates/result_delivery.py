"""Resolve desktop results without treating a mutable workspace export as run history."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from ...security.paths import require_workspace_path
from ..core.run_states import is_terminal
from ..i18n import _
from ..navigation import NavKey
from ..widgets.toast import ToastManager
from ._window_ref import _WindowDelegate
from .navigation_host import goto_nav

if TYPE_CHECKING:
    from ..core.config_model import CrawlConfig
    from ..runner.worker_task_runner import WorkerTaskRunner
    from ..views.chart_view import ChartView
    from ..views.file_list import FileList
    from ..views.professional_review import EvidenceView
    from ..views.result_table import ResultTable


class _WorkspaceSource(Protocol):
    def current_workspace(self) -> Path: ...


class _DeliveryHost(Protocol):
    """Only the window state used to present results; widgets are wired after construction."""

    _project_root: Path
    _config: CrawlConfig
    _task_runner: WorkerTaskRunner
    _result_table: ResultTable
    _chart_view: ChartView
    _file_list: FileList
    _evidence_view: EvidenceView

    @property
    def _run_delegate(self) -> _WorkspaceSource: ...


_RECORD_FORMATS = ("csv", "jsonl", "xlsx", "parquet", "duckdb")
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024


def _manifest(workspace: Path) -> tuple[str, dict[str, Path]] | None:
    """None means no manifest; malformed/unavailable manifests never authorize a CSV fallback."""
    output = workspace / "output"
    latest: tuple[str, dict[str, Path]] | None = None
    unpublished = False
    for name in ("pipeline_summary.json", "summary.json"):
        path = output / name
        if not path.is_file():
            continue
        try:
            with require_workspace_path(path, root=workspace).open("rb") as stream:
                raw = stream.read(_MAX_MANIFEST_BYTES + 1)
            if len(raw) > _MAX_MANIFEST_BYTES:
                raise ValueError
            summary = json.loads(raw)
            export = summary["export"] if name == "pipeline_summary.json" else summary
            outcome = export.get("delivery_outcome")
            if (name == "pipeline_summary.json" and "files" not in export
                    and isinstance(outcome, dict) and outcome.get("status") == "not_published"
                    and (summary.get("status"), outcome.get("reason")) in (
                        ("cancelled", "cancelled"), ("failed", "resource_limit"),
                    )):
                unpublished = True
                continue  # The latest run is not the owner of the last verified delivery.
            files = export["files"]
            if not isinstance(files, dict):
                raise ValueError
            run_id = summary.get("run_id")
            if export.get("run_id") is not None and export["run_id"] != run_id:
                raise ValueError
            # Use actual export paths, not filenames inferred from a format setting.
            found = {}
            for fmt in _RECORD_FORMATS:
                declared = files.get(fmt)
                if not isinstance(declared, str):
                    continue
                ref = Path(declared)
                base = output if ref.parent == Path(".") else workspace
                target = base / ref
                if target.suffix.lower() == f".{fmt}" and target.is_relative_to(output):
                    target = require_workspace_path(target, root=workspace)
                    if target.is_file():
                        found[fmt] = target
            if latest is not None and latest[0] != run_id:
                # A separate export may have overwritten these same files.
                return ("", {})
            latest = (run_id if isinstance(run_id, str) else "", found)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            return ("", {})
    return ("", {}) if unpublished and latest is None else latest


@dataclass(frozen=True)
class _Selection:
    workspace: Path
    run_id: str | None = None
    history: bool = False
    download_dir: Path | None = None
    explicit_csv: Path | None = None
    verified: bool = False


class ResultDelivery(_WindowDelegate[_DeliveryHost]):
    _selection: _Selection | None = None
    _config_workspace: Path | None = None
    _navigating = False

    def _clear(self, message: str, *, workspace: Path | None = None, database: Path | None = None,
               run_id: str | None = None) -> None:
        mw = self._mw
        mw._result_table.clear(message, database=database, run_id=run_id)
        mw._evidence_view.set_workspace(workspace)
        mw._chart_view.clear()
        mw._file_list.set_directory(None)

    def workspace_changed(self) -> None:
        current = self._mw._run_delegate.current_workspace()
        if self._config_workspace is not None and self._config_workspace != current and hasattr(self._mw, "_result_table"):
            self._selection = None
            self._clear(_("工作区已切换；请刷新以查看当前交付。"), workspace=current)
        self._config_workspace = current

    def run_state_changed(self, state: str) -> None:
        if state == "failed" and self._selection and self._selection.history:
            return
        if state in {"running", "unconfirmed", "failed"}:
            self._selection = None
            self._clear(_("任务正在运行，尚未交付本次结果。") if state == "running"
                        else _("已创建进程，尚未确认本次结果。") if state == "unconfirmed"
                        else _("任务失败，未载入以前的结果。"))

    def _navigate(self) -> None:
        # Changing the sidebar row synchronously requests the active workspace.
        # Do not let that implicit load overwrite this explicit click/drop.
        self._navigating = True
        try:
            goto_nav(self._mw, NavKey.RESULTS)
        finally:
            self._navigating = False

    def open_current_working(self) -> None:
        mw = self._mw
        runner = mw._task_runner
        workspace, run_id = runner.delivery_workspace, runner.working_run_id
        if workspace is None or not run_id or workspace.resolve() != mw._run_delegate.current_workspace().resolve():
            ToastManager.instance().info(_("没有可用的当前工作记录；任务需开启暂存变更记录。"))
            return
        database = workspace.resolve() / "state.sqlite3"
        if not database.is_file() or database.resolve() != database:
            ToastManager.instance().info(_("当前工作记录数据库不可用。"))
            return
        from ..views.working_records_dialog import WorkingRecordsDialog

        dialog = WorkingRecordsDialog(database, run_id, mw._result_table)
        dialog.exec()

    def open_verified_delivery(self) -> None:
        workspace = self._mw._run_delegate.current_workspace().resolve()
        self._selection = _Selection(workspace, verified=True)
        self.refresh()

    def open_history(self, workspace: str, run_id: str | None) -> None:
        path = (self._mw._project_root / Path(workspace).expanduser()).resolve()
        self._selection = _Selection(path, run_id, history=run_id is not None)
        self._navigate()
        message = self._render(self._selection)
        if message and not run_id:
            ToastManager.instance().warning(message)

    def open_file(self, path: Path) -> None:
        self._selection = _Selection(path.parent, explicit_csv=path)
        self._navigate()
        self._render(self._selection)

    def load_workspace(self, workspace: Path | None, download_dir: Path | None) -> None:
        if self._navigating:
            return
        mw = self._mw
        self.workspace_changed()
        if download_dir is not None and self._selection and self._selection.history:
            # A worker can finish while the user is reading a different history row.
            self.refresh()
            return
        path = (workspace or mw._run_delegate.current_workspace()).resolve()
        runner = mw._task_runner
        completed_here = runner.delivery_workspace == path and is_terminal(runner.state)
        expected = runner.delivery_run_id if download_dir is not None or completed_here else None
        self._selection = _Selection(path, expected, download_dir=download_dir)
        self._render(self._selection)

    def refresh(self) -> None:
        if self._selection is None:
            self.load_workspace(None, None)
        else:
            self._render(self._selection)

    def _render(self, selection: _Selection) -> str:
        mw = self._mw
        ws, run_id = selection.workspace, selection.run_id
        db = ws / "state.sqlite3"
        database = db if db.is_file() and db.resolve().is_relative_to(ws) else None
        if selection.explicit_csv is not None:
            self._clear("")
            mw._result_table.load_csv(selection.explicit_csv)
            mw._chart_view.load_csv(selection.explicit_csv)
            return ""

        manifest = _manifest(ws)
        owner, files = manifest or ("", {})
        formats = " · ".join(f"{fmt.upper()}: {path}" for fmt, path in files.items())
        message = ""
        if selection.history:
            if not run_id:
                message = _("这条旧历史没有流水线运行 ID，无法确认结果归属。未显示工作区的当前文件。")
            else:
                message = _("运行 {0} 的历史结果。").format(run_id)
                if owner == run_id and formats:
                    message += _(" 交付清单列出：{0}。这些文件会随工作区更新。").format(formats)
                elif owner and owner != run_id:
                    message += _(" 当前交付属于运行 {0}，未作为所选运行的结果显示。").format(owner)
                message += (_(" 点击「整次运行质量」按此 ID 查看记录。") if database
                            else _(" 未找到可按此 ID 读取记录的状态库。"))
        elif selection.verified:
            if not owner or not files:
                message = _("没有找到可按清单打开的交付文件。不会读取暂存记录或无清单文件。")
        elif mw._task_runner.is_running and mw._task_runner.delivery_workspace == ws:
            message = _("任务正在运行，尚未交付本次结果。")
        elif run_id is not None and (not run_id or owner != run_id):
            message = _("无法核实本次运行的交付，未载入工作区的其他结果。")
        elif manifest is None:  # Legacy workspace preview only, never a specific run.
            legacy_files = [path for folder in (ws / "output", ws)
                            for path in (folder / "records.csv", folder / "records.jsonl")
                            if path.is_file() and path.resolve().is_relative_to(ws)]
            if len(legacy_files) == 1 and legacy_files[0].suffix == ".csv":
                files = {"csv": legacy_files[0]}
            elif legacy_files:
                message = _("未找到交付清单，无法确认这些工作区文件的运行归属：{0}").format(
                    " · ".join(map(str, legacy_files)))
        if not message and "csv" not in files:
            message = (_("本次交付没有可预览的 CSV。数据文件：{0}").format(formats)
                       if formats else _("没有找到可确认的结果文件：{0}").format(ws))

        self._clear(message, workspace=ws, database=database, run_id=run_id or None)
        if message:
            return message
        # Only the receipt can associate a workspace CSV with a JSONL and an owning run.
        mw._result_table.load_csv(files["csv"], delivery_evidence=(owner, files.get("jsonl")))
        mw._chart_view.load_csv(files["csv"])
        # The downloads folder belongs to the workspace, not to a particular run.
        if run_id is None:
            directory = ws / "artifacts"
            if not directory.is_dir():
                directory = selection.download_dir or ws / mw._config.download.output_dir
            mw._file_list.set_directory(directory)
        return ""
