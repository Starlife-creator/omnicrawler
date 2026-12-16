from __future__ import annotations

import argparse
import contextlib
import os
import sys
import threading
from dataclasses import replace
from multiprocessing.connection import Listener
from pathlib import Path
from typing import Any

from ..core.logging_utils import configure_logging
from ..services.application_service import ApplicationService
from .execution_backend import _read_session, _write_session
from .result_state import succeeded_payload

#: 会话文件消失后，worker 再等多久才判定自己成了孤儿并退出。
#: 30 秒足够覆盖「宿主 shutdown 后清会话文件」的正常时序（正常路径 worker 早已退出），
#: 又短到不会让一个被遗忘的进程长期占用监听与内存。
_ORPHAN_GRACE_SECONDS = 30.0


class WorkerRuntime:
    def __init__(self, session_file: Path) -> None:
        self.session_file = session_file
        self.session = _read_session(session_file)
        self.service = ApplicationService(self.session.config_path)
        if self.session.desktop_trial is not None:
            self.service._desktop_trial = self.session.desktop_trial
        self.state: dict[str, Any] = {"status": "starting", "session_id": self.session.session_id}
        self._lock = threading.Lock()
        self._shutdown = threading.Event()

    def run(self) -> int:
        listener = Listener(
            self.session.address, family=self.session.family,
            authkey=self.session.auth_token.encode("utf-8"),
        )
        # 套接字现在落在系统临时区（短路径，避免 sun_path 超限）：显式收紧文件权限，
        # 与后端侧目录 0700 形成两道；认证仍由上面的 authkey 承担。
        if self.session.family == "AF_UNIX":
            with contextlib.suppress(OSError):
                os.chmod(self.session.address, 0o600)
        ready = replace(self.session, status="running", pid=os.getpid())
        _write_session(self.session_file, ready)
        with self._lock:
            self.state = {"status": "running", "session_id": self.session.session_id, "pid": ready.pid}
        thread = threading.Thread(target=self._execute, name="omnicrawler-task", daemon=True)
        thread.start()
        self._start_orphan_watchdog()
        try:
            while not self._shutdown.is_set():
                connection = listener.accept()
                try:
                    request = connection.recv()
                    connection.send(self._handle(request))
                except (EOFError, OSError) as exc:
                    try:
                        connection.send({"ok": False, "error": str(exc)})
                    except OSError:
                        pass
                finally:
                    connection.close()
        finally:
            listener.close()
            if self.session.family == "AF_UNIX":
                Path(self.session.address).unlink(missing_ok=True)
        return 0

    def _start_orphan_watchdog(self) -> None:
        """会话文件消失 ⇒ 本 worker 已被宿主遗忘，退出（防孤儿进程长期驻留）。

        ## 为什么需要（2026-11-29 实测发现的真缺陷）

        实测本机有 **6 个 ``worker_main`` 进程从 2026-11-25 一直活到现在**（3 天），
        每个都还占着 ``AF_PIPE`` 监听、``accept()` 阻塞。它们的
        ``worker-session.json`` **早已不存在**（测试的临时目录被清掉了）。

        根因链：

        1. worker 以 ``DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`` 启动
           （``execution_backend.start``）—— **故意的**，为了让 GUI 关掉后任务继续跑；
        2. 所以父进程死掉不会带走它（这本身是对的）；
        3. 但「宿主不再认识我」这件事**没有任何一方会告诉 worker**：
           宿主侧的清理路径（``_clear_session``）只删内存里的引用，
           测试清临时目录时把 ``worker-session.json`` 一起删了；
        4. worker 于是永远停在 ``accept()`` —— 没有超时、没有空闲回收。

        ## 判据为什么是「会话文件消失」

        会话文件是**唯一**由宿主创建、worker 只读的存活凭据。它消失只有两种含义：
        宿主主动清理了会话，或会话所在的临时工作区被删除。两种都意味着
        「没有人会再来连我了」。

        宽限期（默认 30 s）是为了不与**正常**的删除时序抢跑：``_clear_session``
        发生在 ``shutdown`` 之后，正常路径下 worker 已经收到 `shutdown` 并退出。

        ## 为什么用「文件 mtime 稳定 + 宽限计时」而不是 inotify

        跨平台一致、零依赖，且对「文件被瞬间重写」这种正常操作不敏感。
        """
        def _watch() -> None:
            while not self._shutdown.wait(5.0):
                if self.session_file.exists():
                    continue
                # 文件已消失：再等一个宽限期，避免与宿主的正常清理抢跑
                if self._shutdown.wait(_ORPHAN_GRACE_SECONDS):
                    return
                if self.session_file.exists():
                    continue
                print(
                    f"worker: 会话文件 {self.session_file} 已消失 "
                    f"≥{_ORPHAN_GRACE_SECONDS:.0f}s，判定为孤儿进程，退出",
                    file=sys.stderr,
                    flush=True,
                )
                self._shutdown.set()
                # accept() 阻塞在另一个线程上；直接让进程退出，不再等它。
                # 这是**唯一**能打断阻塞 accept 的跨平台手段（listener.close()
                # 在 Windows 上不会唤醒已阻塞的 accept）。
                os._exit(0)

        threading.Thread(target=_watch, name="omnicrawler-orphan-watchdog", daemon=True).start()

    def _execute(self) -> None:
        try:
            result = self.service.run(resume=self.session.resume_from_checkpoint, callback=self._progress_to_stderr)
        except Exception as exc:
            result = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
        if isinstance(result, dict):
            with self._lock:
                active_run = self.state.get("working_run_id")
                self.state = dict(result)
                if active_run and self.state.get("run_id", active_run) == active_run:
                    self.state["working_run_id"] = active_run
        else:
            # S2.5.47：非 dict 返回正常置终态，不卡 running
            with self._lock:
                self.state = succeeded_payload(result)

    def _progress_to_stderr(self, event: str, details: dict[str, Any]) -> None:
        """把采集进度事件打印为 'PROGRESS: pct% url' 到 stderr（进 local-worker.log）。

        供 GUI 端 LogParser 解析驱动进度条；CLI 用户走 run_task 路径不经此分支。
        """
        if event == "working_run_started":
            run_id = details.get("run_id")
            if isinstance(run_id, str) and len(run_id) == 32 and all(c in "0123456789abcdef" for c in run_id):
                with self._lock:
                    # Scope belongs to the native child; never infer it from the DB's latest run.
                    if not self.state.get("working_run_id"):
                        self.state["working_run_id"] = run_id
            return
        if event != "crawl_progress":
            return
        # 数值安全转换：processed/limit 可能以字符串形式经外部事件传入，避免 str*int / str 除法崩溃
        current = int(details.get("processed") or 0)
        total = int(details.get("limit") or details.get("total") or 0)
        url = (details.get("url") or "")[:70]
        pct = int(current * 100 / total) if total else 0
        print(f"PROGRESS: {pct}% {url}", file=sys.stderr, flush=True)

    def _handle(self, request: Any) -> dict[str, Any]:
        command = request.get("command") if isinstance(request, dict) else ""
        try:
            if command == "status":
                with self._lock:
                    result = {**self.state, "session_id": self.session.session_id}
            elif command in {"pause", "resume", "stop"}:
                result = getattr(self.service, command)()
                with self._lock:
                    self.state["control"] = result
            elif command == "shutdown":
                self._shutdown.set()
                result = {"shutdown": True}
            else:
                raise ValueError(f"未知Worker命令: {command}")
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": True, "result": result}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--session", required=True)
    args = parser.parse_args(argv)
    for name in ("stdout", "stderr", "__stderr__"):
        stream = getattr(sys, name, None)
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    configure_logging("INFO", file_logging=False)
    return WorkerRuntime(Path(args.session).resolve()).run()


if __name__ == "__main__":
    raise SystemExit(main())
