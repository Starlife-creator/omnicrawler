import time

from omnicrawler.runtime.live_concurrency import LiveConcurrency


def test_outcome_window_expires_stale_samples_and_requires_marginal_gain():
    control = LiveConcurrency(4, initial=2, outcome_aware=True)
    base = time.monotonic()
    control.observe_outcome(2, 0.5, task_kind='page', sampled_at=base)
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.1)
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.2)
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.3)
    assert control._outcome_allows_increase(now=base + 0.1) is True
    assert control.outcome_summary(now=base + 200.0)['page']['samples'] == 0
    assert control.outcome_summary(now=base + 200.0)['page']['expired'] == 4
    assert control._outcome_allows_increase(now=base + 200.0) is False


def test_outcome_plateau_step_down_above_two():
    control = LiveConcurrency(4, initial=2, outcome_aware=True)
    base = time.monotonic()
    control.observe_outcome(5, 0.5, task_kind='page', sampled_at=base)
    control.observe_outcome(5, 0.5, task_kind='page', sampled_at=base + 0.1)
    control.observe_outcome(5, 0.5, task_kind='page', sampled_at=base + 0.2)
    control.observe_outcome(5, 0.5, task_kind='page', sampled_at=base + 0.3)
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 3
    for index in range(6):
        control.observe_outcome(5, 0.5, task_kind='page', sampled_at=base + 0.4 + index * 0.1)
    for _ in range(4):
        control.observe(0.01)
    assert control.current == 2
    assert any('平台期' in item['reason'] for item in control.audit)


def test_outcome_plateau_never_drops_below_conservative_two():
    control = LiveConcurrency(4, initial=1, outcome_aware=True)
    base = time.monotonic()
    control.observe_outcome(5, 0.5, task_kind='page', sampled_at=base)
    control.observe_outcome(5, 0.5, task_kind='page', sampled_at=base + 0.1)
    control.observe_outcome(5, 0.5, task_kind='page', sampled_at=base + 0.2)
    for _ in range(4):
        control.observe(0.01)
    assert control.current == 2
    for index in range(6):
        control.observe_outcome(5, 0.5, task_kind='page', sampled_at=base + 0.3 + index * 0.1)
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 2
