import time

from omnicrawler.runtime.live_concurrency import DomainAdmission
from omnicrawler.runtime.user_priority import PrioritySignals, UserPriorityPolicy


def test_priority_recovery_is_gated_by_outcome_and_machine_hold():
    base = time.monotonic()
    policy = UserPriorityPolicy(4, recovery_seconds=15)
    admission = DomainAdmission(4, initial=2, outcome_aware=True, user_priority=policy)
    admission.observe_user_priority(PrioritySignals(True, 10, 20, sampled_at=base))
    admission.observe_user_priority(PrioritySignals(True, 10, 20, sampled_at=base + 1.0))
    assert admission.current == 1
    admission.observe_outcome(2, 0.5, task_kind='page', sampled_at=base + 2.0)
    admission.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 2.1)
    admission.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 2.15)
    admission.observe_user_priority(PrioritySignals(False, 10, 20, sampled_at=base + 2.2))
    admission.observe_user_priority(PrioritySignals(False, 10, 20, sampled_at=base + 17.2))
    assert admission.current == 2
    assert any('恢复' in item['reason'] for item in admission.audit)


def test_priority_recovery_does_not_bypass_machine_hold():
    policy = UserPriorityPolicy(4, recovery_seconds=15)
    admission = DomainAdmission(4, initial=2, outcome_aware=True, user_priority=policy)
    admission.observe_machine_pressure(True)
    admission.observe_outcome(2, 0.5, task_kind='page', sampled_at=2.0)
    admission.observe_outcome(4, 0.5, task_kind='page', sampled_at=2.1)
    admission.observe_user_priority(PrioritySignals(False, 10, 20, sampled_at=2.2))
    admission.observe_user_priority(PrioritySignals(False, 10, 20, sampled_at=17.2))
    assert admission.current == 1


def test_priority_cap_blocks_healthy_climb_between_samples_and_recovers_later():
    policy = UserPriorityPolicy(4, recovery_seconds=15)
    admission = DomainAdmission(4, initial=2, outcome_aware=True, user_priority=policy)
    base = time.monotonic()
    admission.observe_user_priority(PrioritySignals(True, 10, 20, sampled_at=base))
    admission.observe_user_priority(PrioritySignals(True, 10, 20, sampled_at=base + 1.0))
    assert admission.current == 1 and admission.user_priority['limit'] == 1
    for _ in range(12):
        admission.observe(0.01, domain='healthy')
    assert admission.current == 1
    admission.observe_user_priority(PrioritySignals(False, 10, 20, sampled_at=base + 2.0))
    for _ in range(12):
        admission.observe(0.01, domain='healthy')
    assert admission.current == 1
    assert admission.observe_user_priority(PrioritySignals(False, 10, 20, sampled_at=base + 17.0)).limit == 2
    admission.observe_outcome(2, 0.5, task_kind='page', sampled_at=base + 2.0)
    admission.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 2.1)
    admission.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 2.2)
    for _ in range(4):
        admission.observe(0.01, domain='healthy')
    assert admission.current == 2
    admission.observe_user_priority(PrioritySignals(False, 10, 20, sampled_at=base + 17.1))
    assert admission.current <= 2
