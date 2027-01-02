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
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.3)
    summary = control.outcome_summary(now=base + 0.3)
    assert summary['page'] == {'samples': 4, 'expired': 0, 'records': 8, 'seconds': 2.0,
                               'window_seconds': 0.3, 'records_per_second': 26.666667}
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
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.2)
    control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.3)
    for _ in range(8):
        control.observe(0.01)
    assert control.current == 3
    for index in range(6):
        control.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.4 + index * 0.1)
    for _ in range(4):
        control.observe(0.01)
    assert control.current == 2
    control.observe_outcome(8, 0.5, task_kind='page', sampled_at=base + 1.0)
    for _ in range(4):
        control.observe(0.01)
    assert control.current == 2
    assert any('平台期' in item['reason'] for item in control.audit)
    assert control._outcome_allows_increase(now=time.monotonic() + 31.0) is True
    for _ in range(4):
        control.observe(0.01)
    assert control.current == 3


def test_tier_rate_excludes_first_concurrency_wave():
    fresh = [(1, 0.5, 0.0, 2), (1, 0.5, 0.015, 2), (1, 0.5, 0.115, 2), (1, 0.5, 0.215, 2)]
    rates = LiveConcurrency._outcome_tier_rates(fresh)
    assert abs(rates[2] - 2 / 0.215) < 1e-9
