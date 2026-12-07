"""A broken condition must not run a job, lose a sibling result, or leave a live lease."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from omnicrawler.runtime import schedule_conditions, scheduler
from omnicrawler.runtime.schedule_conditions import evaluate_conditions
from omnicrawler.runtime.scheduler import ScheduleStore


def test_cli_condition_faults_are_isolated_and_recover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from omnicrawler.cli import main

    monkeypatch.chdir(tmp_path)
    now = 1000
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(time=lambda: now))
    probe = MagicMock()
    probe.net_if_stats.side_effect = PermissionError("synthetic interface error")
    monkeypatch.setitem(sys.modules, "psutil", probe)
    pipeline = MagicMock()
    pipeline.Pipeline.return_value.__enter__.return_value.run.return_value = {"status": "succeeded"}
    monkeypatch.setitem(sys.modules, "omnicrawler.pipeline", pipeline)
    monkeypatch.setattr("omnicrawler.commands.schedule.load_config", lambda path: path)

    db = tmp_path / "schedules.sqlite3"
    # A database opened by a new process may contain a damaged / incompatible
    # record even if the current add command always writes a JSON object.
    saved_conditions = {
        "broken": ("{", "JSON"),
        "blank": ("", "JSON"),
        "wrong_shape": ("[]", "JSON"),
        "null": ("null", "JSON"),
        "unknown": ('{"future_condition":true}', "识别"),
        "bad_switch": ('{"require_network":[]}', "require_network"),
        "bad_hours": ('{"allowed_hours":["noon"]}', "时段"),
        "network": ('{"require_network":true}', "网络"),
    }
    ids = {}
    with ScheduleStore(db) as store:
        for name in (*saved_conditions, "control"):
            config = tmp_path / f"{name}.yaml"
            config.touch()
            ids[name] = store.add(name, config, 3600)
            if name in saved_conditions:
                with store.conn:
                    store.conn.execute(
                        "UPDATE schedules SET conditions_json=? WHERE schedule_id=?",
                        (saved_conditions[name][0], ids[name]),
                    )

    command = ["--json", "schedule", "--database", str(db)]
    main([*command, "run-due"])
    outcomes = {result["schedule_id"]: result for result in json.loads(capsys.readouterr().out)["results"]}
    main([*command, "list"])
    rows = {row["schedule_id"]: row for row in json.loads(capsys.readouterr().out)["schedules"]}
    assert outcomes.keys() == rows.keys() == set(ids.values())
    assert outcomes[ids["control"]]["status"] == rows[ids["control"]]["last_status"] == "succeeded"
    pipeline.Pipeline.assert_called_once_with(tmp_path / "control.yaml")
    for name, (_, reason_hint) in saved_conditions.items():
        outcome, row = outcomes[ids[name]], rows[ids[name]]
        assert outcome["deferred"] is True and "result" not in outcome
        assert outcome["reason"] == row["last_error"] and reason_hint in row["last_error"]
        assert row["last_status"] == "waiting_condition"
        assert row["lease_token"] is None and row["lease_until"] is None
        assert row["next_run_at"] > now

    # The operator restores the network probe; no edit, re-add or lease reset is needed.
    probe.net_if_stats.side_effect = None
    probe.net_if_stats.return_value = {"eth0": SimpleNamespace(isup=True, flags="up,running")}
    pipeline.Pipeline.reset_mock()
    now = rows[ids["network"]]["next_run_at"]
    main([*command, "run-due"])
    retry = {result["schedule_id"]: result for result in json.loads(capsys.readouterr().out)["results"]}
    assert retry.keys() == {ids[name] for name in saved_conditions}
    assert retry[ids["network"]]["status"] == "succeeded"
    assert all(retry[ids[name]]["deferred"] for name in saved_conditions if name != "network")
    pipeline.Pipeline.assert_called_once_with(tmp_path / "network.yaml")


def test_unexpected_condition_error_is_scoped_to_its_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    normal = schedule_conditions.evaluate_conditions

    def condition_check(conditions: object) -> tuple[bool, str]:
        if conditions == {"require_ac": True}:
            raise RuntimeError("synthetic adapter failure")
        return normal(conditions)

    monkeypatch.setattr(schedule_conditions, "evaluate_conditions", condition_check)
    launched: list[Path] = []
    db = tmp_path / "schedules.sqlite3"
    good, guarded = tmp_path / "good.yaml", tmp_path / "guarded.yaml"
    good.touch()
    guarded.touch()
    with ScheduleStore(db) as store:
        blocked = store.add("guarded", guarded, 60, conditions={"require_ac": True})
        control = store.add("control", good, 60)
        results = {r["schedule_id"]: r for r in store.run_due(launched.append)}
    assert launched == [good]
    assert results[blocked]["deferred"] and results[control]["ok"]
    with ScheduleStore(db) as reopened:
        retained = {r["schedule_id"]: r for r in reopened.list()}
        assert retained[blocked]["last_status"] == "waiting_condition"
        assert retained[blocked]["last_error"] == results[blocked]["reason"]
        assert retained[blocked]["lease_token"] is None


@pytest.mark.parametrize("hours", [33, "09", None, [33], [-15], [9.25], [True], [9, "typo"]])
def test_malformed_hours_do_not_disappear_or_wrap(monkeypatch: pytest.MonkeyPatch, hours: object) -> None:
    monkeypatch.setattr(
        schedule_conditions, "datetime",
        SimpleNamespace(now=lambda tz: datetime(2026, 1, 1, 9, tzinfo=tz)),
    )
    allowed, reason = evaluate_conditions({"allowed_hours": hours})
    assert not allowed and "allowed_hours" in reason
    # Preserve existing valid JSON lists, including decimal strings in older data.
    assert evaluate_conditions({"allowed_hours": ["09"]}) == (True, "")
    assert evaluate_conditions({"allowed_hours": []}) == (True, "")


@pytest.mark.parametrize("interface,flags", [
    ("lo0", ""), ("Loopback Pseudo-Interface 1", ""), ("renamed", "up,loopback,running"),
])
def test_loopback_alone_is_not_an_available_network_interface(
    monkeypatch: pytest.MonkeyPatch, interface: str, flags: str,
) -> None:
    probe = MagicMock()
    probe.net_if_stats.return_value = {interface: SimpleNamespace(isup=True, flags=flags)}
    monkeypatch.setitem(sys.modules, "psutil", probe)
    assert evaluate_conditions({"require_network": True}) == (False, "没有检测到可用网络接口")
    probe.net_if_stats.return_value["eth0"] = SimpleNamespace(isup=True, flags="up,running")
    assert evaluate_conditions({"require_network": True}) == (True, "")
