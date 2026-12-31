"""Task execution, stop, progress tracking, and state callbacks."""
from __future__ import annotations

import hashlib
import logging as _run_logging
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtCore import QTimer, Slot
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QSystemTrayIcon

from ...pipeline_ops.desktop_trial import DesktopTrial
from ..core.background_worker import BackgroundWorker, run_worker
from ..core.run_states import is_delivered, is_success, is_terminal, normalize_state, state_label
from ..core.workers import SampleRunWorker
from ..i18n import _
from ..navigation import NavIndex
from ..views.login_session_logic import LoginHintGate
from ..widgets.toast import ToastManager
from ._base import _BaseDelegate


@dataclass(frozen=True, slots=True)
class _RunDelivery:
    workspace: Path
    download_dir: str


_STOPPABLE = frozenset({"running", "paused", "retrying"})


class RunController(_BaseDelegate):
    """Task execution, stop, progress tracking, and state callbacks."""

    #: U4-代码：「需要登录」联动提示的去重门（一次运行只提示一次）。
    #: 用类级 ``None`` 默认值 + 首次使用时创建，而不是重写 ``__init__``——
    #: 后者要在类型层引一次 ``MainWindow``，白添一条进环的依赖。
    _login_hint_gate: LoginHintGate | None = None
    _delivery: _RunDelivery | None = None
    _starting = False
    _trial_requested = False
    _desktop_trial: DesktopTrial | None = None
    _monitor_buttons: tuple[QPushButton, QPushButton, QPushButton] | None = None

    def current_workspace(self) -> Path:
        mw = self._mw
        return (mw._project_root / Path(mw._config.workspace).expanduser()).resolve()

    def _snapshot_accepted_proof(self, trial: Any) -> dict[Path, bytes]:
        """Keep a still-bound prior acceptance so a cancelled attempt cannot erase it."""
        digest = getattr(trial, "acceptance_sha256", None)
        if not isinstance(digest, str):
            return {}
        try:
            workspace = self.current_workspace()
        except (AttributeError, OSError, TypeError, ValueError):
            return {}
        acceptance = workspace / "preflight_acceptance.json"
        try:
            raw = acceptance.read_bytes()
        except OSError:
            return {}
        if len(raw) > 1024 * 1024 or hashlib.sha256(raw).hexdigest() != digest:
            return {}
        snapshots = {acceptance: raw}
        sample = workspace / "preflight_sample.json"
        try:
            sample_raw = sample.read_bytes()
        except OSError:
            return snapshots
        if len(sample_raw) <= 4 * 1024 * 1024:
            snapshots[sample] = sample_raw
        return snapshots

    def _restore_accepted_proof(self, snapshots: dict[Path, bytes]) -> bool:
        from ...core.utils import atomic_write

        try:
            for path, raw in snapshots.items():
                atomic_write(path, raw)
        except (OSError, ValueError):
            return False
        return True

    def _capture_delivery(self, workspace: Path | None = None) -> _RunDelivery:
        mw = self._mw
        workspace = workspace if workspace is not None else self.current_workspace()
        mw._running_task_id = mw._config.task_id
        self._delivery = _RunDelivery(workspace, mw._config.download.output_dir)
        return self._delivery

    def attach(self, session_file: Path) -> None:
        if self._mw._task_runner.is_running:
            self._mw._task_runner.reconcile_start(session_file)
            return
        self._capture_delivery(session_file.parent)
        if not self._mw._task_runner.attach(session_file):
            self._mw._running_task_id = None
            self._delivery = None

    def make_controls(self, *, monitor: bool = False) -> tuple[QPushButton, QPushButton, QPushButton]:
        """Both the toolbar and monitor use the same actions and state policy."""
        run, stop, pause = QPushButton(_("▶ 运行")), QPushButton(_("■ 停止")), QPushButton()
        run.clicked.connect(self._mw._request_run)
        stop.clicked.connect(self.stop_task)
        pause.clicked.connect(self.toggle_pause)
        buttons = run, stop, pause
        self._render_controls(buttons, self._mw._task_runner.state)
        if monitor:
            self._monitor_buttons = buttons
        return buttons

    @staticmethod
    def _render_controls(buttons: tuple[QPushButton, QPushButton, QPushButton], state: str) -> None:
        run, stop, pause = buttons
        run.setEnabled(state == "idle" or is_terminal(state))
        stop.setEnabled(state in _STOPPABLE)
        pause.setEnabled(state in {"running", "paused"})
        pause.setText(_("▶ 继续") if state == "paused" else _("Ⅱ 暂停"))

    def _sync_controls(self, state: str) -> None:
        mw = self._mw
        self._render_controls((mw._run_btn, mw._stop_btn, mw._pause_btn), state)
        if self._monitor_buttons is not None:
            self._render_controls(self._monitor_buttons, state)

    def toggle_pause(self) -> None:
        runner = self._mw._task_runner
        if runner.state == "paused":
            runner.resume()
        elif runner.state == "running":
            runner.pause()

    def run_task(self, *, resume: bool = False) -> None:
        """启动任务（**唯一运行出口**）。

        试跑一致性闸（fail-closed）
        -----------------------
        闸门原先只写在 main._request_run 里，于是**任何别的调用点都能绕过**：
        env_checker.quick_experience 与 login_session.resume_after_login
        直接调本方法，实测可在从未试跑的情况下拉起 worker。判据因此下沉到这一处：

        * _task_canvas 缺席、或 trial_matches_fields 不可调用 ⇒ **不放行**；
        * trial_matches_fields() 为假 ⇒ **不放行**。

        两者都给可操作提示并 return，**不启动 worker**。

        为什么 resume 豁免
        ------------------
        resume=True 跑的是**同一次任务**的断点续跑：采集范围与字段在断点产生时
        已经试跑验证过，重跑同一份配置不会引入未验证的规则；而登录后恢复
        （login_session.resume_after_login）时用户可能正在改字段，强行拦住会让人
        **无法续跑**、只能从头再来 —— 那比"用一份已验证过的配置续跑"更糟。
        """
        mw = self._mw
        # U4-代码：新的一次运行重新开始计数（上次跑提示过，不代表这次不需要登录）。
        # 放在最前：即便环境检查没过，用户"又一次点了运行"这件事本身就该重置。
        if self._login_hint_gate is not None:
            self._login_hint_gate.reset()
        if not resume and (not self._trial_gate_open() or (self._trial_requested and self._desktop_trial is None)):
            QMessageBox.warning(
                mw, _("试跑已失效"),
                _("采集范围或字段规则已变更，或交付设置无效。请先完成一次小样本试跑再运行。"),
            )
            return
        from ..core.validator import plugin_source_kinds, validate_full_config
        if not mw._omnicrawler_available:
            mw._env_checker.check_environment(silent=False)
            if not mw._omnicrawler_available:
                QMessageBox.warning(mw, _("无法运行"), _("omnicrawler 命令不可用，请先配置环境。"))
                return
        errors, warnings = validate_full_config(
            mw._config, extra_source_kinds=plugin_source_kinds(mw._project_root)
        )
        if errors:
            QMessageBox.warning(mw, _("配置校验失败"), "\n".join(errors))
            return
        for w in warnings:
            mw._log_console.append_log(w, "warn")
        # 依赖自动检测/提示/安装（决策三）：运行前把缺失依赖（原生 error 阻断 /
        # 插件 warning 不阻断）呈现为带安装按钮的对话框；用户拒装原生依赖 ⇒ 中止。
        if not self._ensure_dependencies():
            return
        if mw._task_runner.is_running:
            ToastManager.instance().info(_("任务正在运行，请先停止或等待完成。"))
            return
        if not mw._config_path:
            mw._config_delegate.save_config_as()
            if not mw._config_path:
                return
        self._sync_controls("starting")
        mw._progress_bar.setRange(0, 0)
        mw._progress_bar.setValue(0)
        mw._progress_url_label.setText("")
        mw._elapsed_label.setText("00:00:00")
        mw._log_console.clear()
        summary_card = getattr(mw, "_run_summary_card", None)
        if summary_card is not None:
            summary_card.clear_summary()
        mw._task_start_time = datetime.now()
        mw._task_elapsed_timer = QTimer(mw)
        mw._task_elapsed_timer.timeout.connect(mw._run_delegate.update_elapsed)
        mw._task_elapsed_timer.start(1000)
        mw._resource_monitor.set_pid(None)
        # ★ S3.1.3 + 竞态修复（2026-09-16 CI 实测）：**先记归属、再启动**。
        # 此前先 `start()` 再赋值，而 `start()` 可能**同步**就走到终态并派发状态回调 ——
        # 回调里的终态分支会把 `_running_task_id` 清成 None，随后这行赋值又把它写回，
        # 于是"结束后应清空"永远不成立（macOS 极快结束的用例上稳定复现）。
        task_id, project_name = mw._config.task_id, mw._config.project_name
        delivery = self._capture_delivery()
        self._starting = True
        try:
            if resume:
                ok = mw._task_runner.start(mw._config, resume=True)
            elif self._desktop_trial is not None:
                from ..runner.worker_task_runner import SavedLocalTrialSelection, _local_trial_source

                if _local_trial_source(mw._config) is None:
                    ok = mw._task_runner.start(mw._config, desktop_trial=self._desktop_trial)
                else:
                    try:
                        path = mw._config_path
                        selection = SavedLocalTrialSelection(path, mw._config_delegate.saved_version_for(path))
                    except (OSError, RuntimeError, ValueError):
                        selection = None  # The runner will reject before publishing a snapshot.
                    ok = mw._task_runner.start(mw._config, desktop_trial=self._desktop_trial,
                                               saved_local_trial=selection)
            else:
                ok = mw._task_runner.start(mw._config)
        finally:
            self._starting = False
        if not ok:
            # 启动失败 ⇒ 本次没有归属，不能把它留给下一次状态回调
            mw._running_task_id = None
            self._delivery = None
        self._sync_controls(mw._task_runner.state if ok else "failed")
        if ok:
            run_config_path = mw._task_runner.config_path or mw._config_path
            workspace = getattr(mw._task_runner, "delivery_workspace", None) or delivery.workspace
            mw._task_history.add_record(
                task_id=task_id, project_name=project_name,
                config_path=str(run_config_path),
                workspace=str(workspace), status="unconfirmed" if mw._task_runner.state == "unconfirmed" else "running",
                **getattr(mw._task_runner, "history_identity", {}))
            if is_terminal(mw._task_runner.state):
                mw._task_history.update_record(task_id, mw._task_runner.state,
                                               **getattr(mw._task_runner, "history_identity", {}))
            else:
                mw._resource_monitor.set_pid(mw._task_runner.get_pid())
                mw._set_status(state_label(mw._task_runner.state))
        else:
            mw._set_status(_("启动失败"))
        mw._nav.setCurrentRow(NavIndex.MONITOR)

    def _trial_gate_open(self) -> bool:
        """试跑一致性闸的判据（fail-closed）。

        用 getattr(..., None) + callable 显式判定，**不用「取不到就默认放行」兜底** ——
        后者会让"画布缺席"这个条件直接通过，等于给闸门装了一个洞。
        """
        canvas = getattr(self._mw, "_task_canvas", None)
        probe = getattr(canvas, "trial_matches_fields", None)
        if not callable(probe):
            return False
        try:
            return bool(probe())
        except Exception as exc:  # noqa: BLE001 - 判据拿不到就按未通过处理
            _run_logging.getLogger(__name__).warning(
                _("试跑一致性判定失败，按未通过处理：%s"), exc)
            return False

    def _ensure_dependencies(self) -> bool:
        """Handle component review separately from Python package installation."""
        mw = self._mw
        if not mw._config_path:
            return True
        reviewing = False
        try:
            from ...core.config import load_config as load_core_config
            from ...pipeline_ops.preflight import run_preflight
            from ..core.config_serializer import verify_yaml_version
            from ..views.dependency_dialog import (
                component_checks,
                dependency_install_items,
                prompt_and_install,
                review_components,
            )

            path = Path(mw._config_path)
            original = mw._config
            # A failed probe is not permission to run with a required engine.
            # An existing workbench project may override the task's OCR settings.
            pdf = original.passthrough.get("processors", {}).get("pdf", {})
            reviewing = bool(original.process_pdf and original.pdf_ocr != "never" and pdf.get("ocr_component"))
            core = load_core_config(path)
            report = run_preflight(core)
            if reviewing:
                checks = report.get("checks") or []
                project = str(core.section("processors")["pdf"].get("project_config", "")).strip()
                override = core.resolve(project) if project else core.workspace / "pdf/project.yaml"
                if (not checks or any(c["code"] == "pdf_project" and c["status"] == "error" for c in checks)
                        or (not override.is_file() and not any(
                            c["code"] == "ocr_component" and c["status"] in {"ok", "error"} for c in checks))):
                    raise ValueError("missing component preflight")
            components = component_checks(report)
            reviewing = bool(components)
            if components:
                # Bind to the already saved revision, not a new hash of a file that
                # could have changed while the preflight was reading it.
                version = mw._config_delegate.saved_version_for(path)
                snapshot = deepcopy(original)

                def current() -> bool:
                    editor = getattr(mw, "_yaml_editor", None)
                    if (not mw.isVisible() or mw._config_path != path or mw._config is not original
                            or mw._config != snapshot or mw._task_runner.is_running
                            or (editor is not None and editor.has_pending_edit())):
                        return False
                    verify_yaml_version(path, version)
                    return True

                if not current():
                    return False
                decision = review_components(mw, components)
                if decision == "cancel" or not current():
                    return False
                if decision == "market":
                    from ..navigation import NavKey
                    from .navigation_host import goto_nav

                    if getattr(mw, "_plugin_market", None) is not None and goto_nav(mw, NavKey.PLUGIN_MARKET):
                        mw._plugin_market.show_components()
                    else:
                        ToastManager.instance().warning(_("无法打开组件市场，本次任务未启动。"))
                    return False
                if decision != "continue" or any(check["status"] == "error" for check in components):
                    return False

            items = dependency_install_items(report)
            if not items:
                return True
            installed = prompt_and_install(
                mw,
                items,
                registry=self._mirror_registry(),
                config_raw=self._config_raw(),
                persist_patch=self._persist_config_patch,
            )
            return installed and (not components or current())
        except Exception as exc:  # noqa: BLE001 - a failed dialog cannot authorize a component branch
            if reviewing:
                _run_logging.getLogger(__name__).warning(_("组件检查已失效，请重新核对任务。"))
                return False
            _run_logging.getLogger(__name__).warning(_("运行前依赖检测失败，跳过：%s"), exc)
            return True

    def _config_raw(self) -> dict[str, Any]:
        """当前 GUI 配置的原始字典（读 ``mirrors`` 节判断镜像是否已启用）。"""
        import yaml

        from ..core.config_serializer import to_yaml

        try:
            return yaml.safe_load(to_yaml(self._mw._config)) or {}
        except Exception as exc:  # noqa: BLE001 - 读不出就按"未启用镜像"处理
            import logging

            logging.getLogger(__name__).warning(_("读取当前配置失败：%s"), exc)
            return {}

    def _persist_config_patch(self, patch: dict[str, Any]) -> None:
        """按桌面常规保存规则持久化已授权的依赖补丁。"""
        mw = self._mw
        if mw._config_path:
            mw._config_delegate.persist_dependency_patch(patch)

    def _mirror_registry(self) -> object | None:
        """构造 MirrorRegistry（未启用时返回 None ⇒ 安装器直连官方源）。"""
        try:
            from ...sources.mirror_registry import MirrorRegistry

            registry = MirrorRegistry(self._mw._config)
            return registry if registry.enabled else None
        except Exception as exc:  # noqa: BLE001
            import logging

            logging.getLogger(__name__).warning(_("镜像注册表不可用：%s"), exc)
            return None

    def stop_task(self) -> None:
        mw = self._mw
        if mw._task_runner.state in _STOPPABLE:
            mw._task_runner.stop()

    def update_elapsed(self) -> None:
        mw = self._mw
        if mw._task_start_time:
            elapsed = datetime.now() - mw._task_start_time
            total_seconds = int(elapsed.total_seconds())
            h, m, s = total_seconds // 3600, (total_seconds % 3600) // 60, total_seconds % 60
            mw._elapsed_label.setText(f"{h:02d}:{m:02d}:{s:02d}")

    @Slot(str, str)
    def on_log_line(self, message: str, level: str) -> None:
        mw = self._mw
        mw._log_console.append_log(message, level)
        # U4-代码：命中 401 / 302→login 时联动提示一次（带"去登录"直达按钮）
        gate = self._login_hint_gate
        if gate is None:
            gate = self._login_hint_gate = LoginHintGate()
        signal = gate.should_announce(message)
        if signal is None:
            return
        ToastManager.instance().show(
            signal.reason,
            kind="warning",
            duration=6000,
            action_text=_("去登录"),
            action_callback=lambda: mw._login_session.open_page(url=signal.login_url),
        )

    def refresh_run_summary(self) -> None:
        """终态时把 runner 备好的摘要四行拉进「运行与历史」页的摘要卡。

        用**拉取**而不是信号推送：切换项目会重建 `_task_runner`（见
        `MainWindow._rebuild_project_components`），connect 在旧 runner 上的槽
        会随它一起失效，而终态回调走的是主窗口上的新 runner。
        """
        card = getattr(self._mw, "_run_summary_card", None)
        if card is None:
            return
        rows = getattr(self._mw._task_runner, "summary_rows", [])
        card.show_rows(list(rows) if isinstance(rows, list) else [])

    @Slot(int, str)
    def on_progress(self, percent: int, url: str) -> None:
        mw = self._mw
        if is_terminal(mw._status_indicator.state):
            return
        mw._progress_bar.setRange(0, 100)
        mw._progress_bar.setValue(percent)
        mw._progress_url_label.setText(url)

    @Slot(str)
    def on_task_state_changed(self, state: str) -> None:
        mw = self._mw
        mw._status_indicator.state = state
        mw._monitor_status.state = state
        # 文案只在 `gui/core/run_states.py` 定义一次（W6.7）；终态判定用核心词表
        label = state_label(state)
        mw._status_text.setText(label)
        mw._monitor_status_text.setText(label)
        self._sync_controls(state)
        if is_terminal(state):
            observed_progress = max(0, mw._progress_bar.value())
            mw._progress_bar.setRange(0, 100)
            mw._progress_bar.setValue(100 if normalize_state(state) == "succeeded" else observed_progress)
            if mw._task_elapsed_timer:
                mw._task_elapsed_timer.stop()
                mw._task_elapsed_timer = None
            # S3.1.3：结束记录归属启动时的 task_id（运行中切换配置不串历史）
            completed_task_id = mw._running_task_id or mw._config.task_id
            if not self._starting:
                mw._task_history.update_record(completed_task_id, state,
                                               **getattr(mw._task_runner, "history_identity", {}))
            mw._running_task_id = None
            delivery, self._delivery = self._delivery, None
            workspace = (
                getattr(mw._task_runner, "delivery_workspace", None) or delivery.workspace
                if delivery is not None else None
            )
            if is_delivered(state):
                # 取消也把**已采到的**结果载入结果页（"已有有效输出受保护"）；
                # 下面的自动打开目录/自动导出/提示音只属于正常完成。
                if workspace is None or delivery is None:
                    mw._auto_load_results()
                else:
                    mw._auto_load_results(workspace, workspace / delivery.download_dir)
            if is_success(state):
                if mw._settings.auto_open_result:
                    mw._open_result_folder(workspace)
                if mw._settings.sound_enabled and not mw._dnd_mode:
                    QApplication.beep()
                if mw._settings.markdown_export_enabled:
                    mw._export_markdown(workspace)
                if mw._tray_icon and mw._tray_icon.isVisible():
                    icon = QSystemTrayIcon.MessageIcon.Information
                    mw._tray_icon.showMessage(_("OmniCrawler"), _("任务已完成！"), icon, 5000)
            mw._resource_monitor.set_pid(None)
            self.refresh_run_summary()
            if mw._task_start_time:
                elapsed = datetime.now() - mw._task_start_time
                mw._finish_label.setText(
                    _("完成: {0}").format(datetime.now().strftime("%H:%M")) + f" ({elapsed.total_seconds():.0f}s)")

    @Slot(str, int)
    def on_task_finished(self, task_id: str, exit_code: int) -> None:
        pass  # state_changed handles everything

    def invalidate_method_trial(self) -> None:
        self._trial_requested = True
        self._desktop_trial = None

    def start_sample_run(self, pages: int | None = None) -> None:
        mw = self._mw
        if not mw._config_path:
            return
        if mw._sample_jobs:
            ToastManager.instance().info(_("已有试跑正在收尾，请等待完成后再试。"))
            return
        # Remember the last accepted binding so a cancelled/timed-out attempt can
        # keep it usable while the saved configuration is unchanged.
        previous_trial = self._desktop_trial
        # Invalidate before the next attempt, including failure before a Worker is created.
        self._trial_requested = True
        self._desktop_trial = None
        pages = 3 if pages is None else pages
        from ..views.task_canvas_logic import crawl_fingerprint

        input_fingerprint = crawl_fingerprint(mw._config)
        input_generation = mw._task_canvas.trial_input_generation
        input_config = mw._config
        input_path = mw._config_path
        try:
            version = mw._config_delegate.saved_version_for(input_path)
            worker = SampleRunWorker(input_path, pages, parent=mw, expected_sha256=version)
        except (OSError, RuntimeError, ValueError) as exc:
            mw._task_canvas.set_trial_result(
                False, _("未开始试跑：{0}").format(exc), input_fingerprint=input_fingerprint,
            )
            ToastManager.instance().warning(_("请核对保存的任务后重新试跑"))
            return

        def still_current() -> bool:
            return (
                mw._config is input_config and mw._config_path == input_path
                and mw._task_canvas.trial_input_generation == input_generation
                and crawl_fingerprint(mw._config) == input_fingerprint
                and worker.input_version_current()
            )

        previous_proof = self._snapshot_accepted_proof(previous_trial)

        def keep_previous_if_current() -> None:
            self._desktop_trial = previous_trial if (
                previous_trial is not None and mw._task_canvas.trial_matches_fields()
            ) else None
            if self._desktop_trial is not None and (
                not previous_proof or not self._restore_accepted_proof(previous_proof)
            ):
                self._desktop_trial = None

        def set_running(running: bool) -> None:
            update = getattr(mw._task_canvas, "set_trial_running", None)
            if callable(update):
                update(running)

        def notice(summary: str) -> None:
            update = getattr(mw._task_canvas, "note_trial_outcome", None)
            if callable(update):
                update(summary, input_fingerprint=input_fingerprint)
            else:
                mw._task_canvas.set_trial_result(False, summary, None, input_fingerprint=input_fingerprint)

        def completed(result: dict[str, Any]) -> None:
            if mw._close_after_background_jobs:
                return
            if not still_current():
                mw._task_canvas.set_trial_result(
                    False, _("配置已变化，请用当前版本重新试跑"), None,
                    input_fingerprint=input_fingerprint,
                )
                ToastManager.instance().warning(_("配置已变化，请用当前版本重新试跑"))
                return
            sample = result.get("sample", {})
            status = str(sample.get("status") or "")
            decision = str(sample.get("decision") or "")
            processed = int(sample.get("processed", 0) or 0)
            records = int(sample.get("records", 0) or 0)
            if decision == "timed_out":
                keep_previous_if_current()
                notice(_("试跑超时：已处理 {0} 页，提取 {1} 条；保留上次有效预览。").format(processed, records))
                ToastManager.instance().warning(_("试跑超时，未更新预览"))
                return
            ok = result.get("ok") is True and sample.get("accepted") is True
            self._desktop_trial = None
            if ok and "candidate_receipt" in result:
                try:
                    self._desktop_trial = DesktopTrial.observed(worker._sample_config, result)
                except ValueError:
                    ok = False
            summary = _("只读试跑处理了 {0} 页，提取了 {1} 条记录。").format(processed, records)
            if not ok:
                summary += _(" 运行状态为 {0}，未通过试跑判定。").format(status)
            mw._task_canvas.set_trial_result(ok, summary, sample, input_fingerprint=input_fingerprint)
            if ok:
                ToastManager.instance().success(_("小样本试跑完成：请在工作台查看结果"))
            else:
                ToastManager.instance().warning(_("试跑未通过：请按工作台中的诊断建议修正"))

        def failed(message: str) -> None:
            if mw._close_after_background_jobs:
                return
            if not still_current():
                mw._task_canvas.set_trial_result(
                    False, _("配置已变化，请用当前版本重新试跑"), None,
                    input_fingerprint=input_fingerprint,
                )
                ToastManager.instance().warning(_("配置已变化，请用当前版本重新试跑"))
                return
            self._desktop_trial = None
            if "只读试跑" in message and "登录" in message:
                summary = _("需要登录：只读试跑不执行登录。请先登录，或改用无需登录的只读样本。")
                details = dict(status="login_required", decision="login_required",
                               processed=0, records=0, error=message)
            else:
                summary = _("试跑失败：{0}").format(message)
                details = dict(status="failed", processed=0, records=0, error=message)
            mw._task_canvas.set_trial_result(
                False, summary, details, input_fingerprint=input_fingerprint,
            )
            ToastManager.instance().warning(_("小样本试跑未通过，请在工作台查看结果"))

        def interrupted() -> None:
            if mw._close_after_background_jobs:
                return
            if not still_current():
                mw._task_canvas.set_trial_result(
                    False, _("配置已变化，请用当前版本重新试跑"), None,
                    input_fingerprint=input_fingerprint,
                )
                ToastManager.instance().warning(_("配置已变化，请用当前版本重新试跑"))
                return
            keep_previous_if_current()
            notice(_("试跑已取消，保留上次有效预览。"))
            ToastManager.instance().info(_("已取消本次试跑"))

        worker.succeeded.connect(completed)
        worker.failed.connect(failed)
        worker.interrupted.connect(interrupted)
        worker.finished.connect(worker.deleteLater)
        worker.finished.connect(lambda: set_running(False))
        worker.finished.connect(lambda: mw._finish_sample_job(worker))
        mw._sample_jobs.append(worker)
        set_running(True)
        worker.start()
        ToastManager.instance().info(_("正在独立工作区试跑 {0} 页，不会改变正式任务断点").format(pages))

    def cancel_sample_run(self) -> None:
        mw = self._mw
        jobs = list(mw._sample_jobs)
        if not jobs:
            ToastManager.instance().info(_("没有正在运行的试跑。"))
            return
        for worker in jobs:
            worker.requestInterruption()
        ToastManager.instance().info(_("正在取消试跑，保留上次有效预览。"))

    def export_markdown(self, workspace: Path | None = None) -> None:
        mw = self._mw
        workspace = workspace if workspace is not None else self.current_workspace()
        csv_path = next(
            (
                path
                for path in (workspace / "output" / "records.csv", workspace / "records.csv")
                if path.is_file()
            ),
            None,
        )
        if csv_path is None:
            _run_logging.getLogger(__name__).warning(_("自动导出 Markdown 跳过：未找到结果文件 records.csv 于 %s"), workspace)
            return
        from omnicrawler.services.markdown_export import export_results_markdown

        filepath = Path(csv_path)
        jsonl = filepath.with_name("records.jsonl")
        target = filepath.with_name("records.md")

        class _AutoMarkdownWorker(BackgroundWorker):
            def work(self) -> str:
                export_results_markdown(
                    csv_path=filepath,
                    jsonl_path=jsonl if jsonl.is_file() else None,
                    output_path=target,
                    include_evidence=True,
                )
                return str(target)

        run_worker(
            _AutoMarkdownWorker(),
            on_succeeded=lambda path: mw._statusbar.showMessage(
                _("已自动导出 Markdown：{0}").format(path), 6000
            ),
            on_failed=lambda err: _run_logging.getLogger(__name__).warning(_("自动导出 Markdown 失败: %s"), err),
        )
