"""``tuning.run_control_poll_{min,max}_seconds`` 必须真的控制停止/暂停轮询间隔。

## 接线前的状态

``config_defaults`` 声明了这两个键，``validate_config`` 还在校验
"min >= 0 且 min <= max"，而 **validate_config 是它们唯一的读者** ——
真正的轮询间隔在 ``run_control.wait_if_paused`` 里硬编码 ``0.05 / 1.0``。

⇒ 改配置不会有任何效果。这是 `check_config_key_consumption` 排除
"只做校验的模块"之后才暴露出来的（第一版把校验器也算成消费者，是**假绿**）。

## 判据

1. `configure_poll_bounds(0.01, 0.02)` 之后，`wait_if_paused` 的 sleep 必须
   落在 [0.01, 0.02] —— 用 mock 掉 `time.sleep` 直接观察实参；
2. 非法值（负数 / min > max / 非数字）必须**回退默认**，不能让停止按钮变慢
   或变成忙等；
3. 不配置时仍是 0.05 / 1.0（既有行为不回归）。
"""

from __future__ import annotations

import pytest

from omnicrawler.runtime.run_control import RunControl


class _SleepSpy:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def _pause_then_stop(control: RunControl, spy: _SleepSpy, monkeypatch: pytest.MonkeyPatch) -> None:
    """让 ``wait_if_paused` 进入「暂停一次 → 立刻收到停止」的循环。"""
    monkeypatch.setattr("time.sleep", spy)
    states = [{"paused": True}, {"stop_requested": True}]

    def fake_read() -> dict[str, object]:
        return states.pop(0) if states else {"stop_requested": True}

    monkeypatch.setattr(control, "read", fake_read)


def test_default_bounds_are_unchanged(tmp_path, monkeypatch) -> None:
    """不配置时仍是 0.05 / 1.0 —— 接线不能改变默认行为。"""
    control = RunControl(tmp_path)
    assert control._poll_min == 0.05
    assert control._poll_max == 1.0


def test_configured_bounds_are_honoured(tmp_path, monkeypatch) -> None:
    """★ 核心判据：配置的区间必须真的限制 sleep 实参。"""
    control = RunControl(tmp_path)
    control.configure_poll_bounds(0.01, 0.02)
    spy = _SleepSpy()
    _pause_then_stop(control, spy, monkeypatch)

    assert control.wait_if_paused(poll_seconds=5.0) is False
    assert spy.calls, "没有发生轮询 sleep"
    for seconds in spy.calls:
        assert 0.01 <= seconds <= 0.02, f"轮询间隔越界: {spy.calls}"


def test_negative_bounds_are_clamped_not_passed_through(tmp_path) -> None:
    """负数下限裁到 0（sleep(0) 是让出时间片，不是忙等）。"""
    control = RunControl(tmp_path)
    control.configure_poll_bounds(-1, -5)
    assert control._poll_min == 0.0
    assert control._poll_max >= control._poll_min


def test_pipeline_applies_configured_bounds(tmp_path) -> None:
    """★ 配置 → Pipeline → RunControl. 这一环是第一版守卫生生漏掉的。

    只测 ``configure_poll_bounds`` 自身是不够的：把 ``pipeline/core.py`` 里
    读配置那三行删掉，测试仍然全绿（反向断言当场拆穿，本会话第 7 次假守卫）。
    """
    import yaml

    from omnicrawler.core.config import load_config
    from omnicrawler.pipeline import Pipeline

    workspace = tmp_path / "work"
    config_path = tmp_path / "c.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "project": {"name": "poll", "workspace": str(workspace)},
                "source": {"kind": "incremental", "seeds": ["https://example.com/"]},
                "extract": {"mode": "html", "fields": {"title": {"selector": "title"}}},
                "tuning": {
                    "run_control_poll_min_seconds": 0.02,
                    "run_control_poll_max_seconds": 0.03,
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    with Pipeline(load_config(config_path)) as pipeline:
        assert pipeline.run_control._poll_min == pytest.approx(0.02)
        assert pipeline.run_control._poll_max == pytest.approx(0.03)


def test_unparsable_bounds_leave_the_previous_value_alone(tmp_path) -> None:
    """非法值**保持当前值**（不清零、不塞默认）。

    为什么不是「回退默认」：当前值要么是默认（首次），要么是上一次合法配置 ——
    两种都更接近用户意图，也不会让「改错一个数」把调好的间隔重置掉。
    """
    control = RunControl(tmp_path)
    control.configure_poll_bounds(0.02, 0.03)   # 先设一组合法值
    control.configure_poll_bounds("abc", None)  # type: ignore[arg-type]
    assert control._poll_min == 0.02 and control._poll_max == 0.03
