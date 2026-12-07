"""计划条件判定（时段 / 电源 / 网络）。

A-P2-5：psutil 缺失时，电源 / 网络条件此前被**静默跳过**（fail-open）——
未安装 psutil 的精简环境里，「仅接通电源时运行」「要求联网」等用户配置被
无声忽略。现在改为 fail-closed：配置了对应条件而 psutil 不可用时直接拒绝本次
运行，并在返回原因里显式标注「条件依赖不可用」；时段条件不依赖 psutil，不受影响。
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime

logger = logging.getLogger(__name__)

#: psutil 缺失且条件被配置时返回的统一拒绝原因（状态 / 日志 / 测试共用口径）
PSUTIL_UNAVAILABLE_REASON = (
    "条件依赖 psutil 不可用：电源 / 网络检查无法执行，按安全策略拒绝本次运行"
    "（安装 psutil 后才能检查所选条件）"
)
_BATTERY_UNAVAILABLE_REASON = "无法读取电源或电量信息，无法确认所选的电源条件"
_INVALID_MINIMUM_REASON = "最低电量须为 0 到 100 之间的百分比"
_CONDITION_KEYS = frozenset({"allowed_hours", "minimum_battery_percent", "require_ac", "require_network"})
_INVALID_HOURS_REASON = "允许运行时段（allowed_hours）须是 0 到 23 的 UTC 整点列表"


def _evaluate_hours(raw: object) -> tuple[bool, str]:
    if not isinstance(raw, list):
        return False, _INVALID_HOURS_REASON
    hours: set[int] = set()
    for value in raw:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            return False, _INVALID_HOURS_REASON
        try:
            hour = int(value)  # Keep decimal string hours from older schedules.
        except ValueError:
            return False, _INVALID_HOURS_REASON
        if not 0 <= hour < 24:
            return False, _INVALID_HOURS_REASON
        hours.add(hour)
    if hours:
        hour = datetime.now(UTC).hour
        if hour not in hours:
            return False, f"当前小时 {hour}（UTC）不在允许运行时段"
    return True, ""


def _loopback(name: str, flags: str) -> bool:
    # psutil reports comma-separated flags on Unix but none on Windows.
    label = name.casefold()
    return (
        "loopback" in flags.split(",")
        or label in {"lo", "lo0", "loopback"}
        or (label.startswith("loopback pseudo-interface ") and label.rsplit(" ", 1)[-1].isdecimal())
    )


def evaluate_conditions(conditions: object) -> tuple[bool, str]:
    if not isinstance(conditions, dict):
        return False, "运行条件无法读取：需要 JSON 对象，请检查定时计划"
    if not conditions:
        return True, ""
    if conditions.keys() - _CONDITION_KEYS:
        return False, "当前版本无法识别全部运行条件，请检查定时计划"
    for key in ("require_ac", "require_network"):
        flag = conditions.get(key, False)
        if not isinstance(flag, int) or flag not in (0, 1):
            return False, f"运行条件 {key} 须为布尔值"
    allowed, reason = _evaluate_hours(conditions.get("allowed_hours", []))
    if not allowed:
        return False, reason

    raw_minimum = conditions.get("minimum_battery_percent")
    try:
        minimum = 0.0 if raw_minimum is None else float(raw_minimum)
    except (TypeError, ValueError, OverflowError):
        return False, _INVALID_MINIMUM_REASON
    if not 0 <= minimum <= 100:
        return False, _INVALID_MINIMUM_REASON
    require_ac = bool(conditions.get("require_ac"))
    # Missing, null and 0 all mean no minimum (including schedules saved by the CLI).
    power_condition = require_ac or minimum > 0
    network_condition = bool(conditions.get("require_network"))

    if power_condition or network_condition:
        try:
            import psutil
        except ImportError:
            # A-P2-5：fail-closed——条件被配置而依赖缺失时不再静默放行。
            logger.warning("psutil 不可用：电源 / 网络条件按 fail-closed 拒绝本次运行")
            return False, PSUTIL_UNAVAILABLE_REASON

        if power_condition:
            try:
                battery = psutil.sensors_battery()
            except Exception as exc:  # Unsupported APIs and sensor/permission errors differ by platform.
                logger.warning("无法读取电源状态：%s", type(exc).__name__)
                return False, _BATTERY_UNAVAILABLE_REASON
            plugged = getattr(battery, "power_plugged", None)
            if not isinstance(plugged, bool):
                return False, _BATTERY_UNAVAILABLE_REASON
            if not plugged:
                if require_ac:
                    return False, "电脑未接通电源"
                percent = getattr(battery, "percent", None)
                if not isinstance(percent, (int, float)) or not 0 <= percent <= 100:
                    return False, _BATTERY_UNAVAILABLE_REASON
                if percent < minimum:
                    return False, f"电量 {percent:.0f}% 低于 {minimum:.0f}%"
        if network_condition:
            try:
                active = any(
                    stats.isup and not _loopback(name, getattr(stats, "flags", ""))
                    for name, stats in psutil.net_if_stats().items()
                )
            except Exception as exc:  # Interface inspection can be unavailable or denied by the OS.
                logger.warning("无法读取网络接口状态：%s", type(exc).__name__)
                return False, "无法读取网络接口状态，无法确认所选的网络条件"
            if not active:
                return False, "没有检测到可用网络接口"
    return True, ""
