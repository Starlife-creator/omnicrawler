import time

from omnicrawler.runtime.live_concurrency import LiveConcurrency


def test_outcome_window_requires_valid_records_and_buckets_by_task_kind():
    control = LiveConcurrency(4, initial=2, outcome_aware=True)
    base = time.monotonic()
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 2
    control.observe_outcome(0, 0.5, task_kind='page', sampled_at=base)
    control.observe_outcome(0, 0.5, task_kind='page', sampled_at=base + 0.1)
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 2
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.2)
    summary = control.outcome_summary(now=base + 0.2)
    assert summary['page'] == {'samples': 3, 'expired': 0, 'records': 4, 'seconds': 1.5,
                               'window_seconds': 0.2, 'records_per_second': 20.0}
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 3


def test_outcome_aware_disabled_on_direct_constructor_preserves_legacy_climb():
    control = LiveConcurrency(4, initial=2)
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 3


def test_conservative_step_explores_once_then_requires_marginal_gain():
    control = LiveConcurrency(5, initial=2, outcome_aware=True)
    base = time.monotonic()
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base)
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.1)
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 3
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.2)
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.3)
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.4)
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 2
    control.observe_outcome(8, 0.5, task_kind='page', sampled_at=base + 0.5)
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 3
