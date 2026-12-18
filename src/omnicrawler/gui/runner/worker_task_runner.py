from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
import uuid
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from ...core.utils import utcnow
from ...pipeline_ops.desktop_trial import DesktopTrial
from ...runtime.execution_backend import LocalWorkerBackend, WorkerSession
from ..core.config_model import CrawlConfig
from ..core.config_serializer import save_yaml
from ..core.run_states import is_terminal, normalize_state
from ..core.validator import check_task_destination, plugin_source_kinds, validate_full_config
from ..i18n import _
from .log_parser import LogParser
from .run_summary import build_run_summary_card, load_pipeline_summary

_MAX_SAVED_TASK = 16 * 1024 * 1024
_LOCAL_TRIAL_VERSION = _("无法核对已保存的本地任务版本。请保存后重新试跑。")
_LOCAL_TRIAL_RELOCATION = (
    _("任务快照会改变本地文件的解析目录。")
    + _("请在已保存任务的 source.local_root 中明确指定原先已授权的本地输入目录，然后重新试跑。")
)


@dataclass(frozen=True, slots=True)
class SavedLocalTrialSelection:
    """Native selected document and known post-save version, not fields from a task."""
    path: Path
    sha256: str


def _local_trial_source(config: CrawlConfig) -> dict | None:
    source = config.passthrough.get("source")
    return (source if config.source_kind == "file" and isinstance(source, dict)
            and source.get("local_files") is not None else None)


def _unsafe_local_path(path: Path) -> bool:
    return (not path.is_absolute() or str(path).startswith(("\\\\", "//"))
            or any(part.is_symlink() or part.is_junction() for part in (path, *path.parents))
            or path.resolve() != path)


def _verified_saved_trial_selection(selection: SavedLocalTrialSelection) -> None:
    """Hash only the already selected file; do not reparse or resolve secret references."""
    path = selection.path
    if not re.fullmatch(r"[0-9a-f]{64}", selection.sha256) or _unsafe_local_path(path):
        raise ValueError(_(_LOCAL_TRIAL_VERSION))
    before = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or before.st_size > _MAX_SAVED_TASK:
        raise ValueError(_(_LOCAL_TRIAL_VERSION))
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                           | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not os.path.samestat(before, opened) or _unsafe_local_path(path):
            raise ValueError(_(_LOCAL_TRIAL_VERSION))
        data = stream.read(_MAX_SAVED_TASK + 1)
    if len(data) > _MAX_SAVED_TASK or hashlib.sha256(data).hexdigest() != selection.sha256:
        raise ValueError(_(_LOCAL_TRIAL_VERSION))


def _literal_local_trial_paths(parent: Path, source: dict) -> frozenset[Path] | None:
    """Lexical diagnostic only; execution still uses the core file authority and proof."""
    local_root = source.get("local_root")
    files = source.get("local_files")
    if not isinstance(files, list) or not files:
        return None
    parts = [local_root] if local_root is not None else []
    parts.extend(files)
    if any(not isinstance(value, str) or not value.strip() or "$" in value
           or value.startswith(("~", "secret://", "\\\\", "//")) for value in parts):
        return None  # Dynamic/ambiguous declarations remain subject to the existing exact Worker guard.
    root = Path(os.path.normpath(parent / (local_root or ".")))
    paths = frozenset(Path(os.path.normpath(root / path)) for path in files)
    if any(not path.is_relative_to(root) for path in paths):
        return frozenset()  # No authorized literal set at this location.
    return paths


def _check_local_trial_relocation(source: dict, selection: SavedLocalTrialSelection, target: Path) -> None:
    _verified_saved_trial_selection(selection)
    if _unsafe_local_path(target.parent):
        raise ValueError(_(_LOCAL_TRIAL_VERSION))
    before = _literal_local_trial_paths(selection.path.parent, source)
    after = _literal_local_trial_paths(target.parent, source)
    if before and after is not None and before != after:
        raise ValueError(_(_LOCAL_TRIAL_RELOCATION))


def _save_snapshot(config: CrawlConfig, target: Path) -> tuple[Path, str]:
    """Publish the complete YAML without clobbering a prior or competing snapshot."""
    if target.is_symlink():
        raise ValueError(_("不能使用符号链接作为任务快照"))
    check_task_destination(config, target)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".snapshot-") as scratch:
        stage = Path(scratch) / "task.yaml"
        digest = save_yaml(config, stage)
        for index in range(2):
            candidate = target if index == 0 else target.with_name(f"{target.stem}_{uuid.uuid4().hex}.yaml")
            try:
                # Both operations fail if another file arrived while serializing.
                if os.name == "nt":
                    stage.rename(candidate)
                else:
                    os.link(stage, candidate)
            except FileExistsError:
                if index:
                    raise
                continue
            return candidate, digest
    raise FileExistsError(target)


def _with_control(state: str, control: object) -> str:
    """Overlay acknowledged controls only on an active run.

    During collection WorkerRuntime keeps its top-level status running and
    returns the last control response separately. A terminal outcome always wins.
    """
    if state in {"running", "paused", "retrying"} and isinstance(control, dict):
        if control.get("stop_requested") is True:
            return "stopping"
        if control.get("paused") is True:
            return "paused"
    return state


def _worker_state(result: dict[str, object]) -> str:
    return _with_control(normalize_state(str(result.get("status", "running"))), result.get("control"))


def _derive_worker_command(omnicrawler_path: str) -> list[str] | None:
    """从用户指定的 CLI 路径推导配套 worker 可执行。

    F35：GUI「手动指定路径」所选可执行应对实际 worker 运行生效；
    仅当路径是真实文件且同目录存在 omnicrawler-worker.exe 时采用，
    否则回退 backend 自动探测（sys.executable 或冻结同目录 worker）。
    """
    if not omnicrawler_path or omnicrawler_path == "omnicrawler":
        return None
    candidate = Path(omnicrawler_path).expanduser()
    if not candidate.is_file():
        return None
    worker = candidate.parent / "omnicrawler-worker.exe"
    if worker.is_file():
        return [str(worker)]
    return None


class WorkerTaskRunner(QObject):
    """Qt adapter for the reconnectable LocalWorkerBackend."""

    log_line = Signal(str, str)
    progress = Signal(int, str)
    state_changed = Signal(str)
    task_finished = Signal(str, int)

    def __init__(
        self,
        omnicrawler_path: str = "omnicrawler",
        project_root: Path | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._omnicrawler_path = omnicrawler_path
        self._project_root = Path(project_root) if project_root else Path.cwd()
        self._backend = LocalWorkerBackend(worker_command=_derive_worker_command(omnicrawler_path))
        self._state = "idle"
        self._pending_start: WorkerSession | None = None
        self._reconcile_until = 0.0
        self._current_task_id = ""
        self.delivery_run_id = ""  # Pipeline identity, not the GUI task or worker session ID.
        self.working_run_id = ""  # Separate active view; never used as a delivery receipt.
        self._yaml_path: Path | None = None
        # S3.3.1：日志解析器——增量读取 worker 日志，解析 PROGRESS 行驱动进度条
        self._parser = LogParser(on_progress=self.progress.emit)
        self._log_path: Path | None = None
        self._log_offset = 0
        #: worker 的 workspace（终态读 pipeline_summary / metrics 用）。
        self._workspace: Path | None = None
        #: 终态时算好的摘要卡四行；GUI 侧按需**拉取**（不靠信号推送）——
        #: 切换项目会重建 runner，connect 上去的槽会随旧 runner 一起失效。
        self._summary_rows: list[tuple[str, str]] = []
        self._poller = QTimer(self)
        self._poller.setInterval(750)
        self._poller.timeout.connect(self._poll)

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_running(self) -> bool:
        return self._state in {"running", "paused", "stopping", "retrying", "unconfirmed"}

    @property
    def config_path(self) -> Path | None:
        return self._yaml_path

    @property
    def delivery_workspace(self) -> Path | None:
        session = self._backend.session
        return Path(session.workspace) if session is not None else None

    @property
    def history_identity(self) -> dict[str, str]:
        session = self._backend.session
        return {"history_run_id": session.session_id, "run_id": self.delivery_run_id} if session else {}

    def _capture_run_id(self, result: dict[str, object]) -> None:
        run_id = result.get("run_id")
        self.delivery_run_id = run_id if isinstance(run_id, str) else ""

    def set_omnicrawler_path(self, command_path: str) -> None:
        if self.is_running:
            raise RuntimeError(_("任务运行期间不能切换 omnicrawler 命令"))
        self._omnicrawler_path = command_path
        # 无论是否推导出配套 worker，都重建 backend，避免残留旧路径的 worker 命令
        self._backend = LocalWorkerBackend(worker_command=_derive_worker_command(command_path))

    def start(self, config: CrawlConfig, log_level: str = "INFO", *, resume: bool = False,
              desktop_trial: DesktopTrial | None = None,
              saved_local_trial: SavedLocalTrialSelection | None = None) -> bool:
        if resume and desktop_trial is not None:
            self.log_line.emit(_("续跑不能携带新任务的试跑凭据"), "error")
            return False
        if self.is_running:
            self.log_line.emit(_("任务正在运行，请先停止或等待完成。"), "warn")
            return False
        self.working_run_id = ""
        errors, warnings = validate_full_config(
            config, extra_source_kinds=plugin_source_kinds(self._project_root)
        )
        if errors:
            for error in errors:
                self.log_line.emit(error, "error")
            return False
        for warning in warnings:
            self.log_line.emit(warning, "warn")
        if config.has_placeholders():
            self.log_line.emit(_("配置中存在未替换的模板占位符，请先替换后再运行"), "error")
            return False
        usage = shutil.disk_usage(self._project_root)
        if usage.free < 500 * 1024 * 1024:
            self.log_line.emit(_("磁盘剩余空间不足500MB，建议先清理。"), "warn")
        configs = self._project_root / "configs"
        timestamp = (config.created_at or utcnow()).replace(":", "-").replace("T", "_")[:19]
        target = configs / f"{config.project_name}_{timestamp}.yaml"
        source = _local_trial_source(config) if desktop_trial is not None else None
        if source is not None:
            if saved_local_trial is None:
                self.log_line.emit(_(_LOCAL_TRIAL_VERSION), "error")
                self._set_state("failed")
                return False
            try:
                if target.parent != configs:
                    raise ValueError(_(_LOCAL_TRIAL_VERSION))
                _check_local_trial_relocation(source, saved_local_trial, target)
            except (OSError, RuntimeError):
                # Filesystem exception text may contain a private absolute path.
                self.log_line.emit(_(_LOCAL_TRIAL_VERSION), "error")
                self._set_state("failed")
                return False
            except ValueError as exc:
                message = _(_LOCAL_TRIAL_RELOCATION) if str(exc) == _(_LOCAL_TRIAL_RELOCATION) else _(_LOCAL_TRIAL_VERSION)
                self.log_line.emit(message, "error")
                self._set_state("failed")
                return False
        configs.mkdir(parents=True, exist_ok=True)
        self._yaml_path = target
        self.delivery_run_id = ""
        published = False
        previous = self._backend.session
        try:
            if self._yaml_path.parent != configs:
                raise ValueError(_("任务快照名称不能包含路径"))
            self._yaml_path, saved = _save_snapshot(config, self._yaml_path)
            published = True
            if desktop_trial is not None:
                result = self._backend.start(self._yaml_path, desktop_trial=replace(desktop_trial, snapshot_sha256=saved))
            else:
                result = self._backend.start(self._yaml_path, resume=True) if resume else self._backend.start(self._yaml_path)
        except Exception as exc:
            session = self._backend.session
            if (published and session is not None and session is not previous
                    and self._yaml_path is not None and session.config_path == str(self._yaml_path.resolve())):
                # Only our own published process handle can make this an unconfirmed
                # start. The same state can never authorize starting again.
                self._pending_start = session
                self._reconcile_until = time.monotonic() + 30.0
                result = {"status": "unconfirmed"}
                self.log_line.emit(_("已创建本地 Worker，尚未确认。已保留快照，请勿重新启动。"), "warn")
            else:
                if published:
                    self.log_line.emit(_("已保留本次启动快照，便于核对。"), "warn")
                self._yaml_path = None
                self.log_line.emit(_(f"本地Worker启动失败: {type(exc).__name__}: {exc}"), "error")
                self._set_state("failed")
                return False
        self._current_task_id = config.task_id
        active = result.get("working_run_id")
        self.working_run_id = active if isinstance(active, str) else ""
        self._capture_run_id(result)
        self._set_state(_worker_state(result))
        if self._pending_start is None:
            self.log_line.emit(_("独立本地Worker已启动；关闭或重启GUI不会终止任务。"), "info")
        # S3.3.1：接管 LogParser——增量读取 worker 日志（workspace/logs/local-worker.log）。
        # CrawlConfig.workspace 是字符串，须按 AppConfig 规则相对 project_root 解析，与 worker 端落盘路径一致。
        ws = Path(config.workspace)
        if not ws.is_absolute():
            ws = (self._project_root / ws).resolve()
        self._workspace = ws
        self._summary_rows = []
        self._log_path = None if self._pending_start is not None else ws / "logs" / "local-worker.log"
        self._log_offset = 0
        self._parser.reset_stats()
        self._poller.start()
        return True

    def reconcile_start(self, session_file: Path) -> None:
        # Reopening the original task can retry the *same* authenticated read
        # after polling stops. No rereading a replacement endpoint from disk.
        if (self._pending_start is not None and self._backend.session is self._pending_start
                and session_file == self._backend.session_file and not self._poller.isActive()):
            self._reconcile_until = time.monotonic() + 30.0
            self._poller.start()

    def attach(self, session_file: Path) -> bool:
        if self._pending_start is not None:
            return False
        self.working_run_id = ""
        self.delivery_run_id = ""
        try:
            result = self._backend.attach(session_file)
        except Exception as exc:
            self.log_line.emit(_(f"无法重新连接Worker: {exc}"), "error")
            return False
        active = result.get("working_run_id")
        self.working_run_id = active if isinstance(active, str) else ""
        self._capture_run_id(result)
        self._set_state(_worker_state(result))
        self._poller.start()
        self.log_line.emit(_("已重新连接工作区中的本地Worker。"), "info")
        return True

    def pause(self) -> None:
        try:
            self._set_state(_with_control("running", self._backend.pause()))
        except Exception as exc:
            self.log_line.emit(_(f"暂停失败: {exc}"), "error")

    def resume(self) -> None:
        try:
            self._set_state(_with_control("running", self._backend.resume()))
        except Exception as exc:
            self.log_line.emit(_(f"继续失败: {exc}"), "error")

    def stop(self) -> None:
        try:
            self._set_state(_with_control("running", self._backend.stop()))
        except Exception as exc:
            self.log_line.emit(_(f"停止失败: {exc}"), "error")

    def get_pid(self) -> int | None:
        return self._backend.session.pid if self._backend.session else None

    def prepare_session_change(self, workspace: Path) -> bool:
        """Stop once, then let the login view's timer wait for resource/process exit."""
        session = self._backend.session
        if session is not None and Path(session.workspace).resolve() != workspace.resolve():
            return True
        if self.is_running:
            if self.state != "stopping":
                self.stop()
            return False
        self._poller.stop()
        return self._backend.close_for_session_edit()

    def _drain_worker_log(self) -> None:
        """把 worker 真实日志行转发给控制台。

        ★ 2026-12-05：此前这里只 `parse_line(line)` 并**丢弃返回值**，而 `log_line` 的
        全部 emit 都是宿主自造句 —— 于是 robots 拒绝、字段级选择器失败、
        crawl-delay 钳制 WARNING 等 worker 真实告警**从不进 GUI**，
        LogConsole 的 5000 行上限 / 级别过滤 / 搜索高亮 / 脱敏导出对着一条几乎不来的流。

        级别**只用 LogParser 算出的 level**（`log_parser.py` 里已实现显式前缀优先），
        不在这里二次猜。

        半行安全：用 `readline()` 而不是 `for raw in fh` —— 后者会预读缓冲区，
        `tell()` 落在读缓冲末尾而不是已处理行的末尾，下一轮就会**丢行**。
        未以换行结尾的半行（worker 正在写）不消费、不推进 offset。
        """
        if self._log_path is None or not self._log_path.is_file():
            return
        try:
            with self._log_path.open("r", encoding="utf-8", errors="replace") as fh:
                fh.seek(self._log_offset)
                while True:
                    start = fh.tell()
                    raw = fh.readline()
                    if not raw:
                        break
                    if not raw.endswith("\n"):
                        fh.seek(start)
                        break
                    self._log_offset = fh.tell()
                    line = raw.rstrip("\n").rstrip("\r")
                    if line:
                        parsed = self._parser.parse_line(line)
                        self.log_line.emit(line, parsed["level"])
        except OSError:
            pass

    def _emit_run_summary(self) -> None:
        """终态时读 `output/pipeline_summary.json` 并备好四行摘要卡。

        缺文件 / 坏 JSON **不崩**：`load_pipeline_summary` 返回 None，
        卡片退回 `LogParser.get_stats()`（这就是它的真实消费方）并如实说明读不到。
        """
        summary = load_pipeline_summary(self._workspace) if self.delivery_run_id else None
        if summary is not None and summary.get("run_id") != self.delivery_run_id:
            summary = None
        self._summary_rows = build_run_summary_card(summary, log_stats=self._parser.get_stats())

    @property
    def summary_rows(self) -> list[tuple[str, str]]:
        """最近一次终态的摘要卡四行 `(文案, 级别)`；未跑过则为空列表。"""
        return list(self._summary_rows)

    def _start_receipt_matches(self, session: WorkerSession, run_id: str, status: str) -> bool:
        """Check the current snapshot and task's exact run, not the newest workspace run."""
        database = Path(session.workspace) / "state.sqlite3"
        try:
            if not database.is_file() or database.resolve() != database:
                return False
            with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                row = db.execute(
                    "SELECT r.status, r.config_path, i.task_key FROM runs r "
                    "JOIN run_identities i USING(run_id) WHERE r.run_id=?", (run_id,),
                ).fetchone()
            return bool(row and row[0] == status and row[1] == session.config_path
                        and row[2] == "id:" + self._current_task_id)
        except (sqlite3.Error, OSError, ValueError, RuntimeError):
            return False

    def _wait_start(self) -> None:
        self._set_state("unconfirmed")
        if time.monotonic() >= self._reconcile_until:
            self._poller.stop()
            self.log_line.emit(_("尚未确认，已暂停自动检查。可重新打开原任务继续核对，请勿直接重跑。"), "warn")

    def _poll(self) -> None:
        # S3.3.1：增量读取 worker 日志，逐行过 LogParser（命中 PROGRESS 行经 on_progress emit progress）
        self._drain_worker_log()
        pending = self._pending_start
        if pending is not None and self._backend.session is not pending:
            self._wait_start()
            return
        try:
            result = self._backend.status()
        except Exception as exc:
            if pending is not None:
                self._wait_start()
                return
            self._poller.stop()
            self._set_state("failed")
            self.log_line.emit(_(f"Worker连接中断，可从会话文件重新连接: {exc}"), "error")
            return
        active = result.get("working_run_id")
        status = _worker_state(result)
        if pending is not None:
            if (result.get("session_id") != pending.session_id or not isinstance(result.get("status"), str)
                    or (active is not None and not (isinstance(active, str) and re.fullmatch("[0-9a-f]{32}", active)))
                    or (self.working_run_id and active and self.working_run_id != active)):
                self._wait_start()
                return
            if status in {"running", "paused", "stopping", "retrying"}:
                if isinstance(active, str):
                    self.working_run_id = active
                # Keep guarding this handoff until the same worker's terminal.
                self._set_state(status)
                return
            run_id = result.get("run_id")
            if not (status == "failed" and run_id is None) and (
                not is_terminal(status) or not isinstance(run_id, str) or not re.fullmatch("[0-9a-f]{32}", run_id)
                or ((self.working_run_id or active) and run_id != (self.working_run_id or active))
                or not self._start_receipt_matches(pending, run_id, status)
            ):
                self._wait_start()
                return
            self._pending_start = None
        self.working_run_id = active if isinstance(active, str) else ""
        if is_terminal(status):
            self._poller.stop()
            self._capture_run_id(result)
            # 终态前再收一次尾部日志：worker 写完最后一行到 status 变终态之间有窗口，
            # 750ms 的轮询可能正好落在中间，漏掉的就是「失败原因」那一行。
            self._drain_worker_log()
            self._log_path = None  # 任务终态，停止增量读日志
            self._emit_run_summary()
            coverage = result.get("coverage", {})
            if isinstance(coverage, dict) and coverage.get("observed_traversal") == "partial":
                self.log_line.emit(_("发现尚未完整：已知遗漏链接 {0}，未完成请求 {1}，历史未解决路径 {2}。请在任务工具中查看发现遗漏清单；全站覆盖仍未知。").format(
                    coverage.get("known_discovery_gaps", 0), coverage.get("workspace_unfinished_requests", 0),
                    coverage.get("historical_gap_paths", 0)), "warn")
            if status == "partial_success":
                self.log_line.emit(_("任务部分成功(存在错误记录)，见详情。"), "warn")
                # 规范名就是 partial_success：此前压成 finished，界面再也分不出
                # "部分成功"与"完全成功"（W6.7）
                self._set_state("partial_success")
                self.task_finished.emit(self._current_task_id, 0)
            elif status == "succeeded":
                records = int(result.get("records", 0))
                if records == 0:
                    delivery = result.get("export", {}).get("delivery", {})
                    cumulative = delivery.get("cumulative_records")
                    pending = delivery.get("frontier_pending")
                    if cumulative is not None and int(cumulative) > 0 and pending == 0:
                        message = _("本次新增 0 条记录；已有累计 {0} 条，当前没有待处理页面。已有成果可在结果页查看或累计导出。").format(cumulative)
                        level = "info"
                    elif pending is not None and int(pending) > 0:
                        message = _("本次新增 0 条记录，仍有 {0} 个页面待处理；请查看运行详情并按需继续。").format(pending)
                        level = "warn"
                    else:
                        message = _("本次新增 0 条记录；请查看试跑结果与运行详情，确认是否符合预期。")
                        level = "warn"
                    self.log_line.emit(message, level)
                self._set_state("succeeded")
                self.task_finished.emit(self._current_task_id, 0)
            elif status == "cancelled":
                # 取消是**用户意图的结果**，不是失败：用核心状态机的规范名
                # "cancelled"（core/run_state.py 的 RUN_STATES 与 TERMINAL_RUN_STATES
                # 均含它，running→cancelled 也是合法转换），不再与 failed 合并成 error。
                # 退出码仍为 1：与 CLI 一致（commands/run_task.py：
                # status in {"failed","cancelled"} → exit_code = 1），不自创别的码值。
                self.log_line.emit(_("任务已取消，已完成的成果已保留。"), "warn")
                self._set_state("cancelled")
                self.task_finished.emit(self._current_task_id, 1)
            else:
                self._set_state("failed")
                self.task_finished.emit(self._current_task_id, 1)
        elif status != self._state and status in {"running", "paused", "retrying", "stopping"}:
            self._set_state(status)

    def _set_state(self, state: str) -> None:
        if state != self._state:
            self._state = state
            self.state_changed.emit(state)
