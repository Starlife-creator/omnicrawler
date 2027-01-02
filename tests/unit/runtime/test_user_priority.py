from omnicrawler.runtime.live_concurrency import DomainAdmission
from omnicrawler.runtime.user_priority import PrioritySignals, UserPriorityPolicy


def test_missing_foreground_signal_uses_conservative_limit():
    policy = UserPriorityPolicy(6)
    decision = policy.observe(PrioritySignals(None, 10, 20, sampled_at=1.0))
    assert decision.limit == 2 and decision.confidence == 'insufficient'
    assert '保守' in decision.reason and decision.expires_at > 1.0


def test_two_pressure_windows_reduce_and_low_pressure_recovers():
    policy = UserPriorityPolicy(6, recovery_seconds=15)
    assert policy.observe(PrioritySignals(True, 10, 20, sampled_at=0.0)).limit == 2
    assert policy.observe(PrioritySignals(True, 10, 20, sampled_at=1.0)).limit == 1
    low = policy.observe(PrioritySignals(False, 10, 20, sampled_at=2.0))
    assert low.limit == 1
    assert policy.observe(PrioritySignals(False, 10, 20, sampled_at=17.0)).limit == 2


def test_pause_heavy_is_time_bounded_and_fixed_does_not_reduce():
    policy = UserPriorityPolicy(4)
    policy.pause_heavy(10, now=100.0)
    assert policy.observe(PrioritySignals(False, 0, 0, sampled_at=101.0)).limit == 1
    assert policy.observe(PrioritySignals(False, 0, 0, sampled_at=111.0)).limit == 1
    assert policy.observe(PrioritySignals(False, 0, 0, sampled_at=126.0)).limit == 2
    fixed = UserPriorityPolicy(4, mode='fixed')
    assert fixed.observe(PrioritySignals(True, 99, 99, sampled_at=1.0)).limit == 4


def test_domain_admission_applies_priority_cap_with_audit():
    admission = DomainAdmission(4, user_priority=UserPriorityPolicy(4))
    decision = admission.observe_user_priority(PrioritySignals(True, 10, 20, sampled_at=0.0))
    assert decision is not None and admission.current == 2
    admission.observe_user_priority(PrioritySignals(True, 10, 20, sampled_at=1.0))
    assert admission.current == 1
    assert admission.audit and '压力' in admission.audit[-1]['reason']
    assert admission.user_priority and admission.user_priority['mode'] == 'auto'
