"""An operator pause applies to reservations, not to work already admitted."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from omnicrawler.runtime import schedule_conditions, scheduler
from omnicrawler.runtime.scheduler import ScheduleStore


@pytest.mark.parametrize("condition_allowed", [True, False])
def test_cli_skips_disabled_claim_without_advancing_due_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    condition_allowed: bool,
) -> None:
    from omnicrawler.cli import main

    monkeypatch.chdir(tmp_path)
    now = 1000.0
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(time=lambda: now))
    pipeline = MagicMock()
    pipeline.Pipeline.return_value.__enter__.return_value.run.return_value = {"status": "succeeded"}
    monkeypatch.setitem(sys.modules, "omnicrawler.pipeline", pipeline)
    monkeypatch.setattr("omnicrawler.commands.schedule.load_config", lambda path: path)
    monkeypatch.setattr(schedule_conditions, "evaluate_conditions", lambda _: (True, ""))

    db = tmp_path / "schedules.sqlite"
    guarded, sibling = tmp_path / "guarded.yaml", tmp_path / "sibling.yaml"
    guarded.touch()
    sibling.touch()

    def cli(*args: str) -> dict:
        main(["--json", "schedule", "--database", str(db), *args])
        return json.loads(capsys.readouterr().out)

    job = cli("add", "-c", str(guarded), "--every-seconds", "60", "--require-ac")["schedule_id"]
    assert cli("run-due")["results"][0]["status"] == "succeeded"
    [history] = cli("list")["schedules"]
    now = history["next_run_at"]
    control = cli("add", "-c", str(sibling), "--every-seconds", "60")["schedule_id"]
    pending = []

    def pause_during_check(conditions: dict) -> tuple[bool, str]:
        if conditions.get("require_ac"):
            # The exact toggle the GUI calls, on an independent SQLite connection.
            with ScheduleStore(db) as operator:
                row = next(row for row in operator.list() if row["schedule_id"] == job)
                pending.append((row["last_status"], row["last_started_at"]))
                operator.set_enabled(job, False)
            return condition_allowed, "" if condition_allowed else "synthetic condition"
        return True, ""

    pipeline.Pipeline.reset_mock()
    monkeypatch.setattr(schedule_conditions, "evaluate_conditions", pause_during_check)
    outcomes = {item["schedule_id"]: item for item in cli("run-due")["results"]}
    assert pipeline.Pipeline.call_args_list == [call(sibling)]
    assert outcomes[job] == {"schedule_id": job, "ok": True, "skipped": True, "status": "skipped_disabled"}
    assert outcomes[control]["status"] == "succeeded"
    assert pending == [("claimed", history["last_started_at"])]
    rows = {row["schedule_id"]: row for row in cli("list")["schedules"]}
    skipped = rows[job]
    assert skipped["enabled"] == 0 and skipped["last_status"] == "skipped_disabled"
    assert skipped["lease_token"] is None and skipped["lease_until"] is None
    for key in ("last_started_at", "last_finished_at", "next_run_at"):
        assert skipped[key] == history[key]
    assert rows[control]["next_run_at"] == now + 60
    assert cli("run-due")["results"] == []

    # Re-enable and run at the SAME instant: the missed slot was not moved.
    with ScheduleStore(db) as operator:
        operator.set_enabled(job, True)
    monkeypatch.setattr(schedule_conditions, "evaluate_conditions", lambda _: (True, ""))
    pipeline.Pipeline.reset_mock()
    [resumed] = cli("run-due")["results"]
    assert resumed["schedule_id"] == job and resumed["status"] == "succeeded"
    pipeline.Pipeline.assert_called_once_with(guarded)
    assert cli("run-due")["results"] == []


def test_disabling_running_job_preserves_ownership_until_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1000.0
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(time=lambda: now))
    config = tmp_path / "job.yaml"
    config.touch()
    db = tmp_path / "schedules.sqlite"
    with ScheduleStore(db) as owner, ScheduleStore(db) as operator:
        job = owner.add("in flight", config, 60, start_at=now)

        def executor(path: Path) -> str:
            nonlocal now
            [running] = operator.list()
            assert path == config and running["last_status"] == "running"
            assert running["last_started_at"] == now
            operator.set_enabled(job, False)
            now += 200
            assert owner.renew_claim(job, running["lease_token"])
            # A disable/re-enable cycle must not admit a second executor while
            # the first is finishing, even beyond the original lease deadline.
            operator.set_enabled(job, True)
            now = running["lease_until"] + 1
            assert operator.claim_due() == []
            operator.set_enabled(job, False)
            return "finished"

        [result] = owner.run_due(executor)
        assert result == {"schedule_id": job, "ok": True, "status": "succeeded", "result": "finished"}
        [saved] = operator.list()
        assert saved["enabled"] == 0 and saved["last_status"] == "succeeded"
        assert saved["last_finished_at"] == now and saved["next_run_at"] == now + 60
        assert saved["lease_until"] is None and saved["lease_token"] is None
        assert operator.claim_due(now=now + 600) == []
