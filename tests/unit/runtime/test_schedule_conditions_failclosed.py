"""A-P2-5：psutil 缺失时电源 / 网络条件 fail-closed 回归测试。

旧实现把 ``import psutil`` 失败置 None 后直接跳过对应条件（fail-open）；
本文件锁定新语义：条件被配置而依赖不可用时拒绝本次运行并显式标注原因。
"""
from __future__ import annotations

import sys
import types
from datetime import UTC, datetime

import pytest

from omnicrawler.runtime.schedule_conditions import (
    PSUTIL_UNAVAILABLE_REASON,
    evaluate_conditions,
)


def test_no_conditions_passes() -> None:
    allowed, reason = evaluate_conditions({})
    assert allowed is True
    assert reason == ""


def test_hours_condition_independent_of_psutil(monkeypatch: pytest.MonkeyPatch) -> None:
    # 时段条件不依赖 psutil：依赖缺失也不得影响 allowed_hours 判定。
    monkeypatch.setitem(sys.modules, "psutil", None)
    allowed, reason = evaluate_conditions({"allowed_hours": [datetime.now(UTC).hour]})
    assert allowed is True
    assert reason == ""


@pytest.mark.parametrize(
    "condition",
    [{"require_ac": True}, {"minimum_battery_percent": 50}, {"require_network": True}],
)
def test_missing_psutil_fails_closed(monkeypatch: pytest.MonkeyPatch, condition: dict[str, object]) -> None:
    monkeypatch.setitem(sys.modules, "psutil", None)
    allowed, reason = evaluate_conditions(condition)
    assert allowed is False
    assert reason == PSUTIL_UNAVAILABLE_REASON
    assert "psutil" in reason


class _FakeBattery:
    def __init__(self, plugged: bool, percent: float) -> None:
        self.power_plugged = plugged
        self.percent = percent


def _install_fake_psutil(
    monkeypatch: pytest.MonkeyPatch, *, battery: object, network_active: bool
) -> None:
    fake = types.ModuleType("psutil")
    fake.sensors_battery = lambda: battery  # type: ignore[attr-defined]
    fake.net_if_stats = lambda: {  # type: ignore[attr-defined]
        "eth0": types.SimpleNamespace(isup=network_active),
        "lo": types.SimpleNamespace(isup=True),
    }
    monkeypatch.setitem(sys.modules, "psutil", fake)


def test_psutil_present_blocks_on_unplugged(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_psutil(monkeypatch, battery=_FakeBattery(False, 80), network_active=True)
    allowed, reason = evaluate_conditions({"require_ac": True})
    assert allowed is False
    assert "电源" in reason


def test_psutil_present_battery_below_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_psutil(monkeypatch, battery=_FakeBattery(False, 20), network_active=True)
    allowed, reason = evaluate_conditions({"minimum_battery_percent": 50})
    assert allowed is False
    assert "电量" in reason


def test_psutil_present_network_down_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_psutil(monkeypatch, battery=None, network_active=False)
    allowed, reason = evaluate_conditions({"require_network": True})
    assert allowed is False
    assert "网络" in reason


def test_psutil_present_network_up_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_psutil(monkeypatch, battery=None, network_active=True)
    allowed, _reason = evaluate_conditions({"require_network": True})
    assert allowed is True


@pytest.mark.parametrize("conditions", [
    {"require_ac": False}, {"minimum_battery_percent": None}, {"minimum_battery_percent": 0},
])
def test_disabled_power_conditions_need_no_psutil(monkeypatch: pytest.MonkeyPatch, conditions: dict[str, object]) -> None:
    monkeypatch.setitem(sys.modules, "psutil", None)
    assert evaluate_conditions(conditions) == (True, "")


def test_require_ac_accepts_plugged_power_with_no_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_psutil(monkeypatch, battery=_FakeBattery(True, 20), network_active=False)
    assert evaluate_conditions({"require_ac": True, "minimum_battery_percent": None}) == (True, "")


@pytest.mark.parametrize("condition", [{"require_ac": True}, {"minimum_battery_percent": 20}])
@pytest.mark.parametrize("sensor", ["missing", "unsupported", "no_reading"])
def test_explicit_power_condition_defers_if_no_battery_reading(
    monkeypatch: pytest.MonkeyPatch, condition: dict[str, object], sensor: str,
) -> None:
    fake = types.ModuleType("psutil")
    if sensor == "unsupported":
        def unavailable() -> None:
            raise NotImplementedError
        fake.sensors_battery = unavailable  # type: ignore[attr-defined]
    elif sensor == "no_reading":
        fake.sensors_battery = lambda: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psutil", fake)
    allowed, reason = evaluate_conditions(condition)
    assert allowed is False
    assert "电源" in reason or "电量" in reason


def test_network_only_condition_does_not_require_battery_sensor(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = types.ModuleType("psutil")
    fake.net_if_stats = lambda: {"eth0": types.SimpleNamespace(isup=True)}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "psutil", fake)
    assert evaluate_conditions({"require_network": True, "minimum_battery_percent": 0}) == (True, "")


@pytest.mark.parametrize("threshold", ["oops", -1, 101, float("nan")])
def test_invalid_threshold_is_not_treated_as_disabled(monkeypatch: pytest.MonkeyPatch, threshold: object) -> None:
    monkeypatch.setitem(sys.modules, "psutil", None)
    allowed, reason = evaluate_conditions({"minimum_battery_percent": threshold})
    assert not allowed and "最低电量" in reason


def test_missing_battery_percent_does_not_satisfy_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake_psutil(monkeypatch, battery=types.SimpleNamespace(power_plugged=False), network_active=True)
    allowed, reason = evaluate_conditions({"minimum_battery_percent": 20})
    assert not allowed and "电量" in reason


@pytest.mark.parametrize(("plugged", "percent"), [(False, 40), (True, 5)])
def test_battery_threshold_accepts_equality_or_ac(monkeypatch: pytest.MonkeyPatch, plugged: bool, percent: int) -> None:
    _install_fake_psutil(monkeypatch, battery=_FakeBattery(plugged, percent), network_active=False)
    assert evaluate_conditions({"minimum_battery_percent": 40}) == (True, "")
