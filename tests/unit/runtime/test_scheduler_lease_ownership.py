from __future__ import annotations

import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from omnicrawler.runtime import schedule_conditions, scheduler
from omnicrawler.runtime.scheduler import ScheduleStore


def test_renewed_lease_and_stale_finish_cannot_overwrite_new_owner(tmp_path):
    config = tmp_path / "task.yaml"
    config.write_text("project: {}", encoding="utf-8")
    database = tmp_path / "schedules.sqlite"
    with ScheduleStore(database) as owner, ScheduleStore(database) as other:
        job = owner.add("demo", config, 60, start_at=100)
        first = owner.claim_due(now=100, lease_seconds=30)[0]["lease_token"]
        assert owner.renew_claim(job, first, now=125, lease_seconds=30)
        assert other.claim_due(now=131, lease_seconds=30) == []
        second = other.claim_due(now=160, lease_seconds=30)[0]["lease_token"]
        assert second != first
        assert not owner.finish(job, ok=True, now=161, lease_token=first)
        assert not owner.defer(job, "old owner", lease_token=first)
        assert not owner.renew_claim(job, first, now=161)
        assert other.list()[0]["lease_token"] == second
        assert other.finish(job, ok=True, now=162, lease_token=second)
        assert other.list()[0]["next_run_at"] == 222


def test_due_runner_renews_while_executor_is_busy(tmp_path):
    config = tmp_path / "task.yaml"
    config.write_text("project: {}", encoding="utf-8")
    database = tmp_path / "schedules.sqlite"
    started = threading.Event()
    release = threading.Event()
    output = []

    def executor(_path):
        started.set()
        assert release.wait(10)
        return "finished"

    with ScheduleStore(database) as owner, ScheduleStore(database) as other:
        owner.add("busy", config, 60)
        worker = threading.Thread(target=lambda: output.extend(owner.run_due(executor, lease_seconds=3)))
        worker.start()
        try:
            assert started.wait(5)
            assert not release.wait(3.4)
            assert other.claim_due() == []
        finally:
            release.set()
            worker.join(12)
        assert not worker.is_alive()
        assert output and output[0]["ok"]


def test_takeover_during_condition_check_does_not_launch_old_executor(tmp_path, monkeypatch):
    config = tmp_path / "task.yaml"
    config.write_text("project: {}", encoding="utf-8")
    database = tmp_path / "schedules.sqlite"
    entered = threading.Event()
    release = threading.Event()
    launched = []

    def check(_conditions):
        entered.set()
        assert release.wait(10)
        return True, ""

    monkeypatch.setattr(schedule_conditions, "evaluate_conditions", check)
    with ScheduleStore(database) as owner, ScheduleStore(database) as other, ThreadPoolExecutor(1) as pool:
        job = owner.add("demo", config, 60)
        future = pool.submit(owner.run_due, launched.append)
        try:
            assert entered.wait(5)
            current = other.list()[0]
            claim = other.claim_due(now=current["lease_until"] + 1)[0]
            assert claim["lease_token"] != current["lease_token"]
        finally:
            release.set()
        assert future.result(timeout=10) == [
            {"schedule_id": job, "ok": False, "error": "Schedule lease no longer owned"},
        ]
        assert not launched
        assert other.list()[0]["lease_token"] == claim["lease_token"]


@pytest.mark.parametrize("raises", [False, True])
def test_failed_heartbeat_prevents_launch_even_if_later_renewal_would_work(tmp_path, monkeypatch, raises):
    config = tmp_path / "task.yaml"
    config.write_text("project: {}", encoding="utf-8")
    database = tmp_path / "schedules.sqlite"
    entered = threading.Event()
    failed = threading.Event()
    launched = []

    def check(_conditions):
        entered.set()
        assert failed.wait(10)
        return True, ""

    monkeypatch.setattr(schedule_conditions, "evaluate_conditions", check)
    with ScheduleStore(database) as owner:
        job = owner.add("demo", config, 60)
        renew = owner.renew_claim

        def failure_on_heartbeat(*args, **kwargs):
            if threading.current_thread().name == "schedule-lease-heartbeat":
                assert entered.wait(5)
                failed.set()
                if raises:
                    raise sqlite3.OperationalError("synthetic storage error")
                return False
            return renew(*args, **kwargs)

        monkeypatch.setattr(owner, "renew_claim", failure_on_heartbeat)
        result = owner.run_due(launched.append, lease_seconds=3)
        assert result == [{"schedule_id": job, "ok": False, "error": "Schedule lease no longer owned"}]
        assert not launched
        # The fake bad heartbeat left the real row untouched: merely trying a
        # fresh conditional update here would not detect the remembered failure.
        row = owner.list()[0]
        assert renew(job, row["lease_token"], now=row["lease_until"] - 0.1)


def test_renew_cannot_use_time_from_before_waiting_for_its_write_lock(tmp_path, monkeypatch):
    config = tmp_path / "task.yaml"
    config.write_text("project: {}", encoding="utf-8")
    database = tmp_path / "schedules.sqlite"
    blocked = threading.Event()
    now = 115.0
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(time=lambda: now))
    with ScheduleStore(database) as owner, ScheduleStore(database) as other, ThreadPoolExecutor(1) as pool:
        job = owner.add("demo", config, 60, start_at=100)
        token = owner.claim_due(now=100, lease_seconds=30)[0]["lease_token"]
        # Sample when the renewal has submitted a write but SQLite still
        # prevents it from proceeding. No clock sleep, lock timing or takeover.
        owner.conn.set_trace_callback(
            lambda sql: blocked.set() if sql.startswith(("BEGIN IMMEDIATE", "UPDATE schedules")) else None,
        )
        other.conn.execute("BEGIN IMMEDIATE")
        try:
            future = pool.submit(owner.renew_claim, job, token, lease_seconds=30)
            assert blocked.wait(5)
            now = 131.0
        finally:
            other.conn.rollback()
        assert not future.result(timeout=10)
        assert owner.list()[0]["lease_until"] == 130
