import time
from pathlib import Path

from omnicrawler.core.config import AppConfig
from omnicrawler.runtime.live_concurrency import admission_from_tuning


def test_configured_admission_starts_conservative_and_climbs_on_healthy_samples():
    config = AppConfig(Path('c.yaml'), Path.cwd(),
                       {'resources': {'adaptive_concurrency': True}, 'crawl': {}, 'tuning': {}}, Path('ws'))
    admission = admission_from_tuning(config, 4)
    assert admission.current == 2
    base = time.monotonic()
    admission.observe_outcome(2, 0.5, task_kind='page', sampled_at=base)
    admission.observe_outcome(4, 0.5, task_kind='page', sampled_at=base + 0.1)
    admission.observe_outcome(6, 0.5, task_kind='page', sampled_at=base + 0.2)
    admission.observe_outcome(8, 0.5, task_kind='page', sampled_at=base + 0.3)
    for _ in range(8):
        admission.observe(0.01, domain='healthy')
    assert admission.current == 3
    for index in range(5):
        admission.observe_outcome(12, 0.5, task_kind='page', sampled_at=base + 0.4 + index * 0.1)
    for _ in range(4):
        admission.observe(0.01, domain='healthy')
    assert admission.current == 4


def test_direct_constructor_keeps_existing_max_start():
    from omnicrawler.runtime.live_concurrency import LiveConcurrency
    assert LiveConcurrency(4).current == 4


def test_disabled_adaptive_keeps_requested_fixed_tier():
    config = AppConfig(Path('c.yaml'), Path.cwd(),
                       {'resources': {'adaptive_concurrency': False}, 'crawl': {}, 'tuning': {}}, Path('ws'))
    admission = admission_from_tuning(config, 4)
    assert admission.enabled is False and admission.current == 4
